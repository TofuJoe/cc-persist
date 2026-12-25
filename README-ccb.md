# ccb and ocb: isolated cc and oc

`ccb` is `cc` with Claude inside a krun microVM (own kernel). It sees the current folder and
nothing else of yours. Any folder works, git or not. Edits happen directly in your files.

Not for live malware: Claude's login is in the box.

`ocb` is the same box with OpenCode in it. Everything below applies to both unless it says otherwise.

## ocb: OpenCode with the login outside the box
| Command | Does |
|---|---|
| `ocb login` | Prints a Claude Console sign-in link, once for all ocb boxes; pick the workspace in the browser |
| `ocb`, `ocb N`, `ocb N -c` | As `ccb`; `-c` continues the last conversation. Starts on Fable 5.2; `/models` changes it |
| `ocb logout` | Revoke the login and forget the workspace. Needed before switching workspace |

- **How it works:** `ant` (Anthropic's CLI) keeps the login in `~/.local/share/ccb/.login`. `ccb.py` asks it
  for the current access token every minute and passes that to `broker.py`, a container next to the box.
  OpenCode talks to the broker, which adds the token. The box never holds a credential.
- **The broker allows** only messages, token counting and the model list. It refuses web search, web fetch, code
  execution, MCP servers and URL sources on Anthropic's side, since those could carry data out.
- **Only Claude is available.** Your OpenCode config, keys and other providers stay on the host.
- **Network:** Anthropic is reachable only through the broker. `CCB_ALLOW` adds other hosts, as for `ccb`.
- A box can still spend your credit while it runs: set a spend limit on the workspace.
- The login runs out after some weeks; `ocb` then says to run `ocb login`. Running boxes pick it up in about a minute.
- `ant` 2.24.0 came from github.com/anthropics/anthropic-cli, checked against its published SHA-256 file. To update,
  put the new one in `.bin/ant-VERSION/` and change `ANT` in `ccb.py`.
- To start on another model, put its ID in `~/.local/share/ccb/.ocb-model`. One that OpenCode doesn't list is
  added as a copy of Fable 5.2.

## Use
| Command | Does |
|---|---|
| `ccb [claude args]` | Start at the lowest number not running (usually 1) |
| `ccb N`, `ccb N --continue` | Reattach box N, or restart it with its history |
| `ccb log N [folder]` | Every host it contacted or was refused |
| `ccb rm N [folder]` | Sign box N out and delete its sign-in and history; your files stay. Works from anywhere and never opens the folder |
| `ccb ls`, `ccb note N text`, `ccb build` | List boxes, annotate one, rebuild the image |
| `ccb help` | Usage summary; works from any folder |

Detach with Ctrl-\, as in `cc`. The first run per folder and number prints a sign-in link: open it,
approve, paste the code back. Your host login is never shared.

### Which account and workspace
- **Claude plan (default):** Pro/Max/Team/Enterprise. No workspaces; you pick the account or
  organization in the browser.
- **Claude Console:** `CCB_LOGIN=console ccb`, then "Anthropic Console account" and "Sign in with your
  Console account" (not "Create an API key"). Pick the organization and workspace in the browser,
  then `/exit` to start the real session. Billed as API usage, not against the plan.
- To switch a box that is already signed in, type `/login` in it. `/status` shows what is in use.

Put before the command, read when a session starts:
`CCB_READ="$HOME/ai/rules:$HOME/ai/manuals"` (more folders, read-only, `:` between them),
`CCB_ALLOW="registry.npmjs.org pypi.org files.pythonhosted.org"` (extra HTTPS hosts, `*.x.com` works),
`CCB_MEM` (MiB, default 3072), `CCB_CPUS` (default 4), `CCB_NESTED=1` (below).

## Limits on the box
- **Files:** the current folder, `CCB_READ` folders (read-only), and its own home in
  `~/.local/share/ccb/`. Refused: `~`, `~/ai`, `~/vpn`, hidden folders, anything outside your home,
  and this folder.
- **Read-only inside:** `.git`, `.claude`, `.mcp.json`, `.envrc`, `.vscode`, `.opencode`, `opencode.json(c)` at the top of the folder,
  because programs on the host act on them. So commit from the host, and "always allow" choices
  aren't saved to the project. If the box creates one that didn't exist, `ccb` warns on exit.
- **Network:** HTTPS to `api.anthropic.com`, `platform.claude.com` and `CCB_ALLOW`, through
  `proxy.py`. No DNS, LAN or host services. Logs stay in `~/.local/share/ccb/logs/`.
- **Resources:** inside `cc.slice`, like every other session.

## What it does not protect against
- **Your files in that folder.** The box can change or delete any of them immediately. Use git or
  have a backup, and check `git diff` afterwards.
- **Things you run or open later:** scripts, Makefiles, documents with macros, and the guarded
  names in subfolders.
- **Data leaving:** what the box can read, `CCB_READ` folders included, can go to any allowed host, including the Anthropic API
  with someone else's key. Its own login is readable too; `ccb rm` signs out, but if you suspect
  theft also end the session in your Claude account settings.
- A VM escape is possible in principle. Disk use is not capped.

The folder and `CCB_READ` folders get the SELinux label `container_file_t`. Normal programs don't care; a confined
service that needs its own label does. Undo with `restorecon -RF <folder>`.

## VMs inside the box
QEMU for x86-64 and arm64 is in the image. An inner VM can reach nothing the box can't.
- Default: software emulation (`-accel tcg`). Slow, but adds no access to the host.
- `CCB_NESTED=1 ccb`: the box gets `/dev/kvm`, so `-accel kvm -cpu host` works. This exposes the
  host's nested-virtualization code; use it only when you trust what runs there.
- Inner VM memory comes out of the box's, so raise `CCB_MEM` for bigger guests.
