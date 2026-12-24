# Remote Claude

Your own website with Claude Code on your VPS: Claude Code chats in the browser on a computer or a phone, files, skills, instructions and memory. People sign in with a Google account; the owner decides who else may sign in and which sections they see.

Claude runs on your own Claude Pro or Max subscription (you sign in once on the server).

The interface is in Russian by default and can be switched to English in Settings → Appearance.

## What you need

- A VPS with Ubuntu 24.04 x86_64: at least 2 GB of memory (4 GB is better), at least 15 GB of disk, SSH access with `sudo`.
- A Claude Pro or Max subscription.
- A Google account (to sign in to the site) and a Google Cloud project (free, the steps are below).
- Your own domain with an A record pointing to the server, **or** a free Tailscale account.

## Installation

Your AI agent can do the installation: give it [AGENT.md](AGENT.md). In short:

```
git clone <this repository> remote-claude && cd remote-claude
./install.sh configure          # questions: email, domain, sections
sudo ./install.sh               # installation, 10-25 minutes
sudo ./install.sh google        # you: Google Client ID and secret
sudo ./install.sh claude-login  # you: sign in to Claude
sudo ./install.sh doctor        # check
```

The installer's own questions and messages are in Russian.

## Sections

| Section | What it gives | Cost |
|---|---|---|
| Code Web | Claude Code chats, files, history (always on) | subscription limit |
| Console | a server terminal in the browser, owner only | none |
| Skills | shared Claude skills with an editor | none |
| System instructions | each account's own instructions for Claude | none |
| Memory | Claude remembers facts about the user and updates them in chat | none |
| Access | the owner adds emails, opens or closes sections per account, or switches a section off for everyone | none |
| Computers | connect your computer and Chrome so Claude can control them | none |
| API Agent | an agent on OpenAI-compatible API models, owner only | API fees |
| Voice input | speech recognition on the server | +1 GB of memory |

Presets: **minimal** (Code Web, Skills, System instructions), **standard** (adds Console, Memory, Access), **all**. To change them edit `kit.conf`, then run `sudo ./install.sh`.

## How it works

- Claude Code, the portal and the chats run as the user `claude` without a password and without `sudo`.
- Only HTTPS faces the internet: your domain (Caddy with a Let's Encrypt certificate) or Tailscale Funnel. The portal, the sign-in service and the web server listen only inside the server.
- Sign-in is Google through oauth2-proxy. Only listed emails get in, and there is one administrator: the owner.
- If Claude is not available in the server's country, requests to Anthropic go through Cloudflare WARP (`PROXY="warp"`).
- Nightly backups (if enabled): `/var/backups/remote-claude`, kept for 7 days.

## Updating

```
cd remote-claude && git pull && sudo ./install.sh
```

## If something breaks

`sudo ./install.sh doctor` says what is wrong and what to do. Installation log: `/var/log/remote-claude-install.log`. Services: `agent-portal`, `agent-host`, `agent-tmux`, `caddy`, `oauth2-proxy`, `agent-front` (domain).
