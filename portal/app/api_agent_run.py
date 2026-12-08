"""One API Agent turn in the background (decision 227): the model streams, calls tools, sees their results, and goes on until it answers.

The request that sends a message only starts the turn. The page reads the reply as it is being written from live() and the saved steps
from the chat's events, so a reload or a phone going to sleep does not stop the work. Stop ends the stream and kills the running command.
A portal restart does end a turn; the transcript then shows it as interrupted.
"""
import json
import os
import threading
import time

import httpx

from . import api_agent_tools as tools
from . import notify, provider_errors, users

# Without it the provider applied its own default (32 768 for Claude), and a big file written in one tool call was cut in half (19 Nov 2026).
MAX_OUTPUT_TOKENS = 64_000
CUT_CALL = ('Your reply hit the output limit and the arguments of this call were cut off, so it did not run. '
            'Write a big file in several smaller steps: create it with the first part, then append the rest.')
HISTORY_CHARS = 400_000
OLD_RESULT_CHARS = 2_000
KEEP_WHOLE_STEPS = 6
THINKING_CHARS = 20_000
RETRY_WAITS = (2, 6)
# The provider honours all five levels; xhigh and max were missing here, so a chat asking for them lost the level silently.
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')

RUNS: dict[str, 'Run'] = {}
RUNS_LOCK = threading.Lock()


class ProviderError(Exception):
    def __init__(self, text, retry=False, status=None):
        super().__init__(text)
        self.retry = retry
        self.status = status  # the provider's HTTP status, when it sent one


class Run:
    def __init__(self, sid, turn_id):
        self.sid, self.turn_id = sid, turn_id
        self.cancel = threading.Event()
        self.step = 0
        self.cut = False
        self.text = ''
        self.state = 'thinking'
        self.tool = ''
        self.started = time.time()
        self.workspace = None
        self.thread = None
        self.inbox = []      # messages sent while the turn runs; the next model step reads them
        self.closed = False  # the turn has stopped taking new messages

    def live(self):
        return {'running': self.thread is not None and self.thread.is_alive(), 'turn_id': self.turn_id, 'step': self.step,
                'state': self.state, 'text': self.text, 'tool': self.tool, 'started': self.started}


def running(sid):
    run = RUNS.get(sid)
    return run is not None and run.thread is not None and run.thread.is_alive()


def stop(sid):
    run = RUNS.get(sid)
    if run is None or not running(sid):
        return False
    run.cancel.set()
    if run.workspace:
        run.workspace.kill()
    return True


def remove(sid):
    run = RUNS.get(sid)
    if run is None:
        return
    stop(sid)
    if run.thread is not None:
        run.thread.join(timeout=10)
    with RUNS_LOCK:
        if RUNS.get(sid) is run:
            del RUNS[sid]


def history(rows):
    """OpenAI messages from the saved events: each model step with its tool calls, then their results. Old results are shortened
    and the oldest exchanges dropped so the history stays under HISTORY_CHARS."""
    # A message typed while a tool ran is saved between the call and its result; the provider needs it after the results.
    messages, step, last, open_calls, held = [], None, None, set(), []

    def release():
        nonlocal step
        if held:
            messages.extend(held); held.clear(); step = None
        open_calls.clear()

    for row in rows:
        kind, extra = row['kind'], row['extra']
        if kind == 'compact':
            messages.clear(); step = None; last = None; open_calls.clear(); held.clear()
            if (row.get('text') or '').strip():
                messages.append({'role': 'user', 'content': 'Previous conversation summary (earlier messages were compacted):\n' + row['text'].strip()})
            continue
        if kind == 'user':
            if open_calls:
                held.append({'role': 'user', 'content': row['text']})
            else:
                messages.append({'role': 'user', 'content': row['text']}); step = None
        elif kind in ('assistant', 'tool') and extra.get('step') is not None:
            key = (extra['step'], extra.get('turn'))
            if step is None or key != last:
                release()
                step = {'role': 'assistant', 'content': None}
                messages.append(step); last = key
            if kind == 'assistant':
                step['content'] = ((step['content'] or '') + row['text']).strip() or None
            else:
                open_calls.add(extra['id'])
                step.setdefault('tool_calls', []).append({'id': extra['id'], 'type': 'function',
                                                          'function': {'name': extra['name'], 'arguments': extra.get('raw') or '{}'}})
        elif kind == 'assistant':
            release()
            messages.append({'role': 'assistant', 'content': row['text']}); step = None
        elif kind == 'tool_result' and extra.get('tool_id'):
            messages.append({'role': 'tool', 'tool_call_id': extra['tool_id'], 'content': row['text']})
            open_calls.discard(extra['tool_id'])
            if not open_calls:
                release()
    release()
    messages = paired(messages)
    return fit(messages)


def paired(messages):
    """Every tool call needs its result and every result its call; an interrupted step loses the half that is missing."""
    answered = {m['tool_call_id'] for m in messages if m['role'] == 'tool'}
    asked = set()
    out = []
    for m in messages:
        if m['role'] == 'assistant' and m.get('tool_calls'):
            calls = [c for c in m['tool_calls'] if c['id'] in answered]
            asked.update(c['id'] for c in calls)
            m = {**m, 'tool_calls': calls} if calls else {k: v for k, v in m.items() if k != 'tool_calls'}
            if not m.get('content') and not m.get('tool_calls'):
                continue
        if m['role'] == 'tool' and m['tool_call_id'] not in asked:
            continue
        out.append(m)
    return out


def size(messages):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


def fit(messages):
    tool_at = [i for i, m in enumerate(messages) if m['role'] == 'tool']
    for i in tool_at[:-KEEP_WHOLE_STEPS] if len(tool_at) > KEEP_WHOLE_STEPS else []:
        if size(messages) <= HISTORY_CHARS:
            break
        text = messages[i]['content']
        if len(text) > OLD_RESULT_CHARS:
            messages[i] = {**messages[i], 'content': text[:OLD_RESULT_CHARS] + '\n… (older output shortened)'}
    while size(messages) > HISTORY_CHARS:
        starts = [i for i, m in enumerate(messages) if m['role'] == 'user']
        if len(starts) < 2:
            break
        messages = messages[starts[1]:]
    return messages


def stream(post, payload, run):
    """One model step. Returns (text, reasoning, tool_calls, usage). Raises ProviderError; retry=True only before any output arrived."""
    text, reasoning, calls, usage, got = '', '', {}, None, False
    run.cut = False
    with post(payload) as response:
        code = response.status_code
        if code == 400:
            raise ProviderError('The provider refused the request: ' + provider_errors.scrub(response.read()[:300].decode('utf-8', 'replace')), status=400)
        if code != 200:
            verdict = provider_errors.describe(code)
            raise ProviderError(verdict.message, retry=verdict.retry, status=code)
        if 'event-stream' not in response.headers.get('content-type', ''):
            return whole(response.read(), run)
        for line in response.iter_lines():
            if run.cancel.is_set():
                raise tools.Stopped()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get('error'):
                raise ProviderError('The provider stopped the reply: ' + provider_errors.scrub(str(chunk['error'])[:300]), retry=not got)
            usage = chunk.get('usage') or usage
            for choice in chunk.get('choices') or []:
                if choice.get('finish_reason') == 'length':
                    run.cut = True
                delta = choice.get('delta') or {}
                if delta.get('reasoning_content') or delta.get('reasoning'):
                    reasoning += delta.get('reasoning_content') or delta.get('reasoning') or ''
                    got = True
                if delta.get('content'):
                    text += delta['content']; got = True
                    run.text, run.state = text, 'writing'
                for call in delta.get('tool_calls') or []:
                    got = True
                    slot = calls.setdefault(call.get('index', 0), {'id': '', 'name': '', 'arguments': ''})
                    slot['id'] = call.get('id') or slot['id']
                    fn = call.get('function') or {}
                    slot['name'] += fn.get('name') or ''
                    slot['arguments'] += fn.get('arguments') or ''
                    run.state, run.tool = 'tool', slot['name']
    ordered = [calls[i] for i in sorted(calls)]
    for n, call in enumerate(ordered):
        call['id'] = call['id'] or f'call_{run.step}_{n}'
    return text, reasoning, ordered, usage


def whole(body, run):
    """A provider that ignores stream=true answers with one JSON completion."""
    try:
        data = json.loads(body)
        message = data['choices'][0]['message']
        run.cut = data['choices'][0].get('finish_reason') == 'length'
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError('The provider sent a reply in an unknown format.') from None
    calls = [{'id': c.get('id') or f'call_{run.step}_{n}', 'name': (c.get('function') or {}).get('name') or '',
              'arguments': (c.get('function') or {}).get('arguments') or '{}'} for n, c in enumerate(message.get('tool_calls') or [])]
    for c in calls:
        if not isinstance(c['arguments'], str):
            c['arguments'] = json.dumps(c['arguments'])
    text = message.get('content') if isinstance(message.get('content'), str) else ''
    run.text = text
    return text, message.get('reasoning_content') or '', calls, data.get('usage')


def add_message(sid, text):
    """A message sent while the turn runs joins it before the model's next step, as typing into a running Code Web chat does.
    The caller has saved it already. False when the turn has just ended: the caller starts a new one."""
    with RUNS_LOCK:
        run = RUNS.get(sid)
        if run is None or run.closed or not running(sid):
            return False
        run.inbox.append(text)
        return True


def take_inbox(run, messages):
    with RUNS_LOCK:
        new, run.inbox = run.inbox, []
    messages.extend({'role': 'user', 'content': text} for text in new)
    return bool(new)


def start(sid, turn_id, request, save, prompt, root, ask):
    """request: the turn's settings (model, effort, messages built from history). save(kind, text, extra) stores an event.
    root: the chat's folder, or a factory taking the cancel flag and returning a Workspace. Returns the Run; refuses (None)
    when this chat already has one."""
    with RUNS_LOCK:
        if running(sid):
            return None
        run = Run(sid, turn_id)
        RUNS[sid] = run
    uid = users.current.get()

    def turn():
        work(run, request, save, prompt, root, ask)
        if not run.cancel.is_set():
            notify.push(uid or users.primary_id(), 'Claude', 'The answer is ready', '/', run.sid)

    run.thread = threading.Thread(target=turn, name=f'api-agent-{sid[:8]}', daemon=True)
    run.thread.start()
    return run


def work(run, request, save, prompt, root, ask):
    try:
        # root is a folder for API Agent; Rustvy passes a factory, because an account other than the owner gets a confined one.
        ws = root(run.cancel) if callable(root) else tools.Workspace(root, run.cancel)
    except OSError as error:
        save('assistant', f'API Agent could not open the chat folder ({error.strerror or error}). Nothing was run.', {'final': True, 'error': True})
        return
    run.workspace = ws
    turn = run.turn_id or str(time.time())
    messages = [{'role': 'system', 'content': prompt}] + request['messages']
    images = request.get('images') or []
    if images and messages[-1]['role'] == 'user':
        messages[-1] = {'role': 'user', 'content': [{'type': 'text', 'text': messages[-1]['content']}] +
                        [{'type': 'image_url', 'image_url': {'url': url}} for url in images]}
    effort = request.get('effort') if request.get('effort') in EFFORTS else None
    try:
        # No step limit (20 Nov 2026): a turn runs until the model answers without tools or the user presses Stop.
        while True:
            run.step += 1
            run.text, run.state, run.tool = '', 'thinking', ''
            take_inbox(run, messages)
            payload = {'model': request['model'], 'messages': messages, 'tools': tools.tools_for(ws), 'stream': True,
                       'stream_options': {'include_usage': True}, 'max_tokens': MAX_OUTPUT_TOKENS}
            if effort:
                payload['reasoning_effort'] = effort
            text, reasoning, calls, usage = step_with_retry(run, request['post'], payload)
            marks = {'step': run.step, 'turn': turn}
            if reasoning.strip():
                save('thinking', reasoning.strip()[:THINKING_CHARS], {})
            if usage:
                save('usage', '', {'usage': usage, 'model': request['model'], **marks})
            if text.strip():
                save('assistant', text, {**marks, 'final': not calls})
            if not calls:
                with RUNS_LOCK:
                    more = bool(run.inbox)
                    run.closed = not more
                if more:
                    # A message arrived while the model was answering: the turn goes on with it instead of leaving it unanswered.
                    messages.append({'role': 'assistant', 'content': text or None})
                    continue
                if not text.strip():
                    save('assistant', 'The model ended its turn without an answer.', {'final': True})
                return
            messages.append({'role': 'assistant', 'content': text or None,
                             'tool_calls': [{'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': c['arguments'] or '{}'}}
                                            for c in calls]})
            shown = []
            for call in calls:
                try:
                    args = json.loads(call['arguments'] or '{}')
                except ValueError:
                    args = {}
                save('tool', '', {**marks, 'id': call['id'], 'name': call['name'], 'raw': call['arguments'] or '{}',
                                  'args': tools.summary(args) if isinstance(args, dict) else ''})
                run.state, run.tool = 'tool', call['name']
                try:
                    result = tools.Result(CUT_CALL, error=True) if run.cut and not args else tools.run(ws, call['name'], call['arguments'], ask)
                except tools.Stopped:
                    save('tool_result', 'Stopped by the user.', {'tool_id': call['id'], 'error': True})
                    raise
                save('tool_result', result.text, {'tool_id': call['id'], 'error': result.error})
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': result.text})
                if result.image:
                    shown.append(result.image)
                if run.cancel.is_set():
                    raise tools.Stopped()
            if shown:
                messages.append({'role': 'user', 'content': [{'type': 'text', 'text': 'Pictures from read_file:'}] +
                                 [{'type': 'image_url', 'image_url': {'url': img['url']}} for img in shown]})
    except tools.Stopped:
        if run.text.strip():
            save('assistant', run.text, {'step': run.step, 'turn': turn})
        save('interrupted', '', {})
    except ProviderError as error:
        if run.text.strip():
            save('assistant', run.text, {'step': run.step, 'turn': turn})
        save('assistant', f'{error} Nothing was repeated; send the message again to retry.', {'final': True, 'error': True})
    except Exception as error:  # the turn must always end with a visible line, never a silent stop
        save('assistant', f'API Agent stopped on an internal error ({type(error).__name__}). Nothing was repeated.', {'final': True, 'error': True})
    finally:
        with RUNS_LOCK:
            run.closed = True
        run.state, run.text, run.tool = 'idle', '', ''
        run.workspace = None


def step_with_retry(run, post, payload):
    last = None
    for attempt, wait in enumerate(RETRY_WAITS + (None,)):
        try:
            return stream(post, payload, run)
        except (httpx.HTTPError, ProviderError) as error:
            last = error
            retry = isinstance(error, httpx.HTTPError) or error.retry
            # A 400 that names the field is the provider saying this model does not take it: drop the field and ask again.
            # The test is the status, not the words of the message: a refused key must never take this path.
            if isinstance(error, ProviderError) and error.status == 400 and 'reasoning_effort' in payload:
                payload = {k: v for k, v in payload.items() if k != 'reasoning_effort'}  # a model without effort levels
                continue
            if isinstance(error, ProviderError) and error.status == 400 and 'max_tokens' in str(error) and 'max_tokens' in payload:
                payload = {k: v for k, v in payload.items() if k != 'max_tokens'}  # a model with a lower output ceiling
                continue
            if not retry or wait is None or run.text:
                raise error if isinstance(error, ProviderError) else ProviderError('The connection to the provider broke.') from None
            run.state = 'retrying'
            if run.cancel.wait(wait):
                raise tools.Stopped()
    # Out of attempts: the last real answer from the provider is what the person needs to see, not a generic line.
    raise last if isinstance(last, ProviderError) else ProviderError('The provider did not answer.')


def compact(key, model, effort, rows, instructions, save, ask, scrub=lambda text: text):
    with RUNS_LOCK:
        if running(key):
            return None
        run = Run(key, 'compact')
        run.state = 'compacting'
        RUNS[key] = run

    def work():
        try:
            prior = history(rows)
            if not prior:
                raise RuntimeError('Nothing to compact yet')
            prompt = 'Summarise the conversation above so the next turn can continue seamlessly with full context of decisions, files, commands, and pending tasks.'
            if instructions:
                prompt += ' Keep especially: ' + instructions
            payload = {'model': model, 'messages': prior + [{'role': 'user', 'content': prompt}], 'max_tokens': 4096}
            if effort:
                payload['reasoning_effort'] = effort
            data = ask(payload)
            msg = ((data or {}).get('choices') or [{}])[0].get('message') or {}
            summary = scrub(str(msg.get('content') or '')).strip()
            if not summary:
                raise RuntimeError('Compaction returned an empty summary')
            save('compact', summary, None)
        except Exception as error:
            save('turn_error', scrub(str(error) or 'Compaction failed'), {'reason': scrub(str(error) or 'Compaction failed')})
        finally:
            run.closed = True

    run.thread = threading.Thread(target=work, daemon=True)
    run.thread.start()
    return run
