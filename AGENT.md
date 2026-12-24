# Instructions for an agent: install Remote Claude on a VPS

You (the agent) are installing Remote Claude on a person's server. Follow the steps in order. Copy the commands as they are.

## Rules

1. Do not invent your own commands and do not edit files in `infra/`, `kit/` or `portal/`. You only change `kit.conf`.
2. If a command ends with the line `ШАГ НЕ ПРОШЁЛ` (step failed) or `ОШИБКА` (error), stop. Show the person the last 30 lines of output and ask what to do. You may repeat the same command once: the installer is safe to re-run.
3. Secrets (the Google Client secret, the Claude sign-in) are entered **only by the person** in their own terminal. Never ask them to send these to you in chat.
4. Run everything that starts with `sudo` on the server, in the repository folder.
5. Installation takes 10–25 minutes. Do not interrupt a command while it is printing.

## Step 0. What is needed first (check with the person)

- A VPS: Ubuntu 24.04, x86_64, at least 2 GB of memory (4 GB is better), at least 15 GB of disk. You are connected over SSH as a user with `sudo`.
- The person has a Claude Pro or Max subscription.
- A Google account they will use to sign in to the site.
- One of two:
  - **their own domain** (for example `claude.example.com`) with an A record pointing to the server's IP, and ports 80 and 443 open at the hosting provider;
  - or a **Tailscale account** (free) if there is no domain.

## Step 1. Clone the repository on the server

```
sudo apt-get update && sudo apt-get install -y git
git clone <repository address the person gave> remote-claude
cd remote-claude
```

If the repository is private, `git clone` asks for a sign-in: ask the person to give access (a token or a deploy key) and do not print the token in chat.

## Step 2. Ask the questions

Ask one at a time and write down the answers:

1. **The owner's Google email** (only this person will be the administrator).
2. **Friends' emails** that may also sign in ("nobody" is fine; they can be added later on the Access page).
3. **Own domain or Tailscale?** With a domain: what is the site name (for example `claude.example.com`)? Check together that its A record already points to the server.
4. **Which country is the server in?** If Claude is not available there (Russia, for example), the WARP proxy is needed.
5. **Which sections?** Offer a preset:
   - **standard** (recommended): Code Web, Console, Skills, System instructions, Memory, Access;
   - **minimal**: Code Web, Skills, System instructions;
   - **all**: standard plus Computers (connect their computer and Chrome), API Agent (an agent on other models, paid per API use), voice input (needs 4 GB of memory).
6. **Nightly backups** on the same server: yes or no (recommend yes).

## Step 3. Write kit.conf

```
cp kit.conf.example kit.conf
nano kit.conf
```

Fill it in from the answers (values in double quotes):

| Answer | What to write |
|---|---|
| owner's email | `OWNER_EMAIL="name@gmail.com"` |
| friends' emails | `MEMBERS="a@gmail.com b@gmail.com"` or `MEMBERS=""` |
| own domain | `SITE_MODE="domain"` and `DOMAIN="claude.example.com"` |
| Tailscale | `SITE_MODE="tailscale"` and `DOMAIN=""` |
| Claude unavailable in the server's country | `PROXY="warp"`, otherwise `PROXY="none"` |
| sections | set each `FEATURE_…` line to `"yes"` or `"no"` |
| backups | `BACKUPS="yes"` or `BACKUPS="no"` |

Check:

```
./install.sh check-config
```

It should print a list with the owner («Владелец»), the address («Адрес») and the sections («Разделы»). Show it to the person and ask whether it is right. If there is a line `ОШИБКА в настройках` (settings error), fix what it names.

## Step 4. Install

```
sudo ./install.sh
```

There are 8 steps, each with a heading `== Шаг N/8`:

- **Step 3 (network), Tailscale only:** a link `https://login.tailscale.com/...` is printed. Give it to the person: they open it and sign in to Tailscale. The command continues by itself.
- **Step 7, Tailscale only:** a link to enable Funnel may appear. The person opens it and presses Enable.
- **Step 7, own domain:** getting the certificate takes up to 3 minutes.

A check runs at the end. A normal result of the first installation:

```
Итог: сервер готов, осталось сделать человеку:
  - Google: ...
  - Claude: ...
```

This means the server is ready and the person still has to do the two sign-ins. If you see `Итог: есть ОШИБКИ` (there are errors), follow rule 2.

## Step 5. Google sign-in (the person does it, you only explain)

Give the person these instructions with their site address filled in:

1. Open https://console.cloud.google.com and create a project (any name).
2. Menu **Google Auth Platform** (formerly APIs & Services → OAuth consent screen): **Get started**, any app name, your support email, audience **External**. Then **Audience → Test users**: add your email and your friends' emails.
3. **Clients → Create client**: type **Web application**. In **Authorized redirect URIs** add exactly `https://SITE-ADDRESS/oauth2/callback`. Press Create.
4. Copy the Client ID and the Client secret.
5. In your own SSH terminal, in the `remote-claude` folder, run `sudo ./install.sh google` and paste them (the secret is not shown on screen).

While the app is in Testing mode only the Test users can sign in. Add new friends both there and on the portal's Access page.

## Step 6. Sign in to Claude (the person does it)

Ask the person to run this in their own SSH terminal, in the `remote-claude` folder:

```
sudo ./install.sh claude-login
```

They pick a theme, choose the Claude subscription sign-in, open the link, sign in and paste the code. When the Claude prompt appears they type `/exit`.

## Step 7. Final check

```
sudo ./install.sh doctor
```

The expected result is `Итог: всё готово. Откройте https://… и войдите почтой …` (all done, open the address and sign in). Tell the person the address. Done.

## Later

- **Update:** `cd remote-claude && git pull && sudo ./install.sh`.
- **Change sections or add emails:** edit `kit.conf`, then `sudo ./install.sh`. Emails are easier to change on the Access page.
- **Something does not work:** `sudo ./install.sh doctor` and show the output to the person. Log: `/var/log/remote-claude-install.log`.
