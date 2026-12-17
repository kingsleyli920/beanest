# Beanest · 豆窝

**A local workspace where your coding agents work together.**

[简体中文](README.zh-CN.md) · English

Give Beanest a goal, choose your installed agents, and follow their work in one conversation. Agents can divide tasks, work on independent files in parallel, ask each other for help, and review deliveries. Beanest keeps the conversation, task board, file versions, and execution records together.

Beanest is an independent, early-stage project for a single user on their own computer. The desktop launcher currently targets macOS. You can also run the same interface in a local browser. It is not affiliated with OpenAI, Anthropic, or Moonshot AI.

![Beanest room page: three partners split a sample task, with peer-reviewed work, work in progress and each partner's quota](docs/assets/beanest-en.jpg)

*A demonstration with fictional data; no real agent calls.*

## What it does

- **Claude Code, Codex, and Kimi Code:** connect locally installed official tools using their existing sign-in. Beanest does not bundle accounts, sell subscriptions, or silently switch to paid API keys.
- **DeepSeek Harness as a pay-per-use partner:** when you want a pay-as-you-go model, add DeepSeek's coding agent as a partner. It is billed to your own API key, with a daily and a monthly spending limit you set. It is used only if you add it; see below.
- **Shared tasks:** agents agree on a task list, then take work from a shared pool: whoever is free takes the next task whose prerequisites are done, and the next step of a chain goes first to the partner who did the step before. Independent tasks run in parallel; the order you list requests in is not taken as an order they must follow. Partners ask each other for help and review each other's results. Partway through, you can say some tasks need not wait, and a free partner picks them up right away; when a task has been started but its owner is busy with something else, another partner can take over files it holds.
- **Persistent work:** keep conversations and deliverables locally, pause or stop work, and continue with existing results. When a partner's quota runs out, its work goes to another available partner; a single remaining partner is labeled "Self-check only". If every partner is out of quota, an autonomous task waits and continues once a partner's quota is confirmed back. When a call fails or Beanest itself is closed, the task picks itself up without a click; while it cannot continue yet, what you send is kept and handed to the partners when it can.
- **Roles and workload:** give each partner a role (builder, reviewer, planner, or your own); roles show on cards and in the conversation. The partners split the work among themselves and adjust the split as they go. You can fix a partner's share or cap it at a percentage, and they divide the rest within that. When an account is down to about 15% of its quota, Beanest gives work to others first. When more tasks can run side by side than there are free partners, the partner with most quota left works on several at once instead of leaving them in line; how many each partner may do at once is set under Partners & quota (3 by default).
- **Projects and permissions:** associate a folder; one permission applies to every partner, and the choices depend on how the work is done. Full development offers Plan and Full Access: Plan uses each tool's own plan or read-only mode, and Full Access uses each tool's own highest permission, so partners can run local commands, use the network, and write the changes they own into your project. Project tasks that Beanest edits for the partners offer Read-only and Edit a copy; changes stay in the development copy and are not merged into your source project. Plan and Build are a separate switch: whether a round only discusses or actually does the work.
- **Readable deliveries:** view documents, code, images, and videos in the conversation. Check whether the work is committed, merged into main, and pushed to GitHub, and ask an agent to commit, merge, and sync it.
- **English and 简体中文:** switch the interface language without translating or rewriting your conversations, project names, or files.

## Install

You need macOS 13 or later and a paid plan with at least one of Claude, ChatGPT or Kimi, or a DeepSeek API key. Open Terminal (in Applications → Utilities), paste this line and press Return:

```bash
curl -fsSL https://raw.githubusercontent.com/kingsleyli920/beanest/main/scripts/install-macos.sh | bash
```

It downloads the package for your Mac's chip, checks its checksum and signature, puts the app in Applications and opens it, without the cannot-verify prompt. Run the same line again to update; your conversations and settings are kept.

You can also download a zip from [Releases](https://github.com/kingsleyli920/beanest/releases). This version is not notarized by Apple, so the first time you open a manual download, allow it under System Settings → Privacy & Security with Open Anyway.

The app carries the Python it needs, so you don't install Python or Node.js. If you don't have Claude Code, Codex or Kimi Code yet, the first screen can run each provider's official install script in one click, and you then sign in with your own account.

## Run from source

You need **Python 3.12+**, **Node.js 22.12+** for the desktop launcher, and at least one supported agent CLI installed and signed in. Provider access, supported models, subscription limits, and terms are managed by each provider. The `python3` that ships with macOS is 3.9 and will not work; install a newer one, for example with `brew install python`, and use it to create `.venv`.

```sh
git clone https://github.com/kingsleyli920/beanest.git
cd beanest
python3 --version   # must be 3.12 or newer
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

On macOS, launch the desktop app:

```sh
scripts/start-coordinator.command
```

The first launch installs the locked Electron dependencies and builds a local app. This needs network access. It does not install agent CLIs or buy services. The resulting app depends on this checkout and its `.venv`; it is not a standalone distributable installer.

For a local browser instead:

```sh
.venv/bin/python -m local_agent_coordinator.room_server
```

Open the loopback URL printed in the terminal. If port 8769 is taken, add `--port` with a free port. The desktop and browser modes use separate runtime directories by default. Keep the service local; this project does not provide a public, multi-user hosting mode.

### Build a standalone macOS app

The app above needs this checkout and its Python environment. To build one you can hand to someone who has neither Python nor Node.js:

```bash
npm --prefix desktop ci
npm --prefix desktop run build:release                 # this Mac's chip
npm --prefix desktop run build:release -- --arch x64   # Intel
```


This needs [uv](https://docs.astral.sh/uv/) and network access at build time. An Apple silicon Mac can build both the Apple silicon and the Intel app, and the app needs macOS 13 or later. The app and a zip land in `runtime/desktop-release/arm64/` or `runtime/desktop-release/x64/`. The app carries its own Python and backend and keeps user data in `~/Library/Application Support/io.github.kingsleyli920.beanest`. Users still install and sign in to their agent CLIs. The build is ad-hoc signed and not notarized, so a zip downloaded in a browser has to be allowed in System Settings the first time.

## Using Beanest

1. Choose your agents and optionally add a project folder.
2. Select **Plan** for read-only discussion or **Build** to create or modify deliverables. Review the task's permissions and each agent's model settings.
3. Send your goal. Watch task ownership, progress, requests for information, and reviewed files in the same chat. You can add information while work continues.
4. Read the delivery and its stated verification limits. Completion of a task is not a guarantee that every possible issue has been tested.

When a working-copy change needs attention, use the read-only comparison to see Beanest's saved deliverable alongside the agent's copy. Preparing a request adds a draft to the message box for you to review and send. Ignoring a notice hides the same evidence for the current browser session and preserves the changes. Check the delivery view for main-branch and GitHub synchronization.

The sidebar language button shows the language you can switch to: **English** in the Chinese interface, and **简体中文** in the English interface. Click it to switch. The preference is saved locally. Changing interface language does not send a model request or change a running task.

Autonomous work continues toward the stated goal until it completes, needs your decision, or you stop it. When a call fails, Beanest continues by itself; if the same stop keeps coming back, it waits longer between tries (1 minute, 5 minutes, up to 1 hour), and the page says why it stopped and when it will try again. When it cannot confirm what a call did, for example whether a process was cleaned up or a commit landed, it does not replay that call: it starts a new round and tells the partners what the last step may already have changed and that a process may still be running, and they check and decide how to carry on. It stops and waits only for something you must decide or permit. While a task is stopped the message box still works, and what you send is kept and handed to the partners when the task can continue. There is no default round or call-count limit. Long-running stability and every provider/version combination are not guaranteed.

From a partner's model button you can also give it a role and set its workload for this task. Leave the workload empty and the partners decide the split by how much each piece of work takes, then change it themselves while working, for example when one of them has nothing to do and another has tasks waiting. Choose Less, Medium or More to fix a partner's share, or set a share limit from 1 to 100 percent: the partners cannot give it more than that, and once it has done that much of the round it takes new tasks only when nobody else can. A change you make while the task is running takes effect with your next message. Each card shows the partner's part of the round so far and its target, and whether you or the partners set it. The role decides which steps it takes part in: **Builder** takes implementation tasks, **Reviewer** only reviews others' changes, **Planner** writes the plan and runs checkpoints, and no role means **All-round**, as before. You can also create your own role with a one-line duty and the steps it joins; custom roles are saved on this computer. A partner that does not plan is not called into planning discussions, which saves quota. When no partner's role fits a step, someone else takes it, so an incomplete set of roles never stalls the task. The task shows what each step of the current round cost. **Quota-saving split** under Task options fills in these roles in one go: the partners you tick only plan and review, and the implementation tasks, which use the most quota, go to the others. Partners whose account you set to a lower workload under Account & quota are ticked first. Nothing changes until you press Apply, and each role can still be changed afterwards.

When an account is down to about 15% of its quota, Beanest gives work to other partners first and leaves it out of plan discussions; a review waits for a busy partner rather than go to it. It is used only when nobody else can take the work, so you keep a little for yourself. The partner card says how much is left.

A partner's current quota and the task's token usage are separate observations. Unknown quota is shown as unknown; it is not zero. Several partner profiles using the same CLI sign-in do not create separate accounts or quota pools.

### DeepSeek Harness (pay-per-use)

DeepSeek's own coding agent, [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (`dsh`), joins as a partner billed per call to your own DeepSeek API key. Install it first (`npm install -g @deepseek-ai/dsh`). In **Partners**, open **Add a tool or separate session**, choose **DeepSeek Harness (pay-per-use API)**, and fill in:

- where the key lives: a local `.env` file and the variable name in it, or a macOS Keychain item;
- the models you want to use and your price for each, per 1M tokens (input, output, cache read, cache write), with optional peak-hour prices and the hours they apply;
- a daily and/or monthly spending cap.

**Beanest never stores the key.** It saves only where the key lives, reads it just before each call, and passes it to that one `dsh` process as `DEEPSEEK_API_KEY`, the variable dsh reads. No other partner receives it, and dsh does not pass it on to the commands it runs. If the key ever appears in what dsh returns, Beanest removes it before recording anything. Each DeepSeek Harness partner has its own dsh home folder, separate from your own `~/.dsh`.

Beanest runs dsh through dsh's own ACP server and its own permission modes: Full Access is dsh's `danger-full-access`, the other permissions are its `read-only` or `workspace-write` sandbox, and a request to widen that sandbox is refused because nobody can answer it mid-call.

The preset's prices are copied from DeepSeek's price page (weekday peak hours in UTC cost twice the off-peak price). They are your numbers: check them and edit them at any time. After each call Beanest prices the tokens dsh recorded for it, subagents included, and adds them to the partner's spend for the day and the month, which the partner card shows against your caps. Below about 15% of a cap the partner is used only when nobody else can take the work. At the cap it gets no new work and the task continues with the other partners; if it is the only partner, the task waits as it does for an exhausted quota and continues when a new day or month starts. If DeepSeek reports an empty balance or refuses the key, the partner stops taking work and its task goes to the others; top up or fix the key, then run its check. These figures are estimates; DeepSeek's bill is the record.

## Permissions and privacy

Beanest stores its own runtime data on your machine. **Local storage does not mean offline inference:** your goal and relevant context are sent to the agents and providers you select.

A development copy is **not an operating-system sandbox**. With Full Access, a native agent may read or write other accessible files, execute commands, and use the network. Choose this mode only for agents and work you trust. Full Access is each tool's own highest permission, and Beanest adds no limits of its own: partners write the changes they own into your project, as when you use them directly. With other permissions, Beanest does not merge a development copy into your source project. Beanest never publishes to GitHub by itself.

A DeepSeek Harness partner's key stays where you put it. Beanest's own files hold only its location.

Runtime databases, conversations, credentials, connection files, logs, screenshots, and local configuration are excluded from this source release. Do not attach them to public issues. See [Security](SECURITY.md) and [Third-party notices](THIRD_PARTY_NOTICES.md).

## Optional MCP access

Install the optional bridge dependencies:

```sh
.venv/bin/python -m pip install -e '.[bridge]'
```

Start Beanest first. Configure your MCP client to run the checkout's `.venv/bin/python` with:

```text
-m local_agent_coordinator.room_mcp --connection /absolute/path/to/beanest/runtime/desktop-rooms/connection.json
```

For the browser service, use `runtime/rooms/connection.json`. That file is a private local control credential: never commit or share it. MCP connects to the existing service rather than starting another scheduler.

## Development

```sh
.venv/bin/python -m unittest discover -s tests -v
node --test tests/room_ui.test.cjs tests/room_i18n.test.cjs
npm --prefix desktop ci
npm --prefix desktop test
```

Tests use temporary state and provider substitutes; they do not establish real provider compatibility or long-running reliability by themselves. The historical text-debug UI is a development surface, not the main Beanest application.

[Contributing](CONTRIBUTING.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Project behavior](docs/projects.md) · [Adapter extensions](docs/extensions.md) · [Room/API contract](docs/room-contract.md)

The detailed engineering documents are currently in Chinese. This README and the Chinese README both cover installation, everyday use, and the important execution boundaries.

## License

Beanest's own source is available under the [MIT License](LICENSE). Dependencies, provider tools, models, subscriptions, and trademarks retain their own licenses and terms. No external agent binaries, Python environment, Electron distribution, or private runtime data are bundled in this repository.
