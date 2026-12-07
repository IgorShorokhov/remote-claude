"""Background tasks that must run to the end. asyncio keeps only a weak reference to a task, so a bare create_task can be collected
half way; keep() holds it until it finishes."""
import asyncio

_alive: set = set()


def keep(task):
    _alive.add(task)
    task.add_done_callback(_alive.discard)
    return task


def spawn(coro):
    return keep(asyncio.get_running_loop().create_task(coro))
