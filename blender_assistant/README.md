# Viewport Assistant

A Blender sidebar for **Codex** and **Claude Code**, using their locally installed
CLI clients and existing sign-ins. Inference runs on the selected provider's
servers; this is not an offline model runtime.

## Use

Open the 3D View sidebar (`N`) → **Assistant**, choose **Codex** or **Claude Code**,
then connect. Enter a prompt in the multiline editor and click **Send Prompt**.
While working, **Send Adjustment** updates the current task. Revised actions
require review. Provider switching is disabled during an active task; finish or
stop it before changing assistants.

With **Codex**, click **Attach Files** to select multiple files of any type, or
mention a local file with `@/absolute/path` or `@"path with spaces"` (relative
mentions resolve from the configured workspace). There is no extension filter.
**Auto** sends raster images as native Codex `localImage` inputs, text/code as
bounded previews, and other files as local binary references. **Send as → Image**
uses the installed CLI's decoder explicitly; **File reference** skips visual
input. Model and CLI decoder limits still apply. Files such as PDF, DOCX, audio,
video and `.blend` assets are references for inspection/import, not automatically
decoded multimodal inputs. Attaching a script never executes it.

The assistant can page through explicitly attached files with a read-only tool.
Text previews are limited to 16,000 characters per file and 48,000 characters in
total; more content is available through paged reads. Binary formats may require
a parser or reviewed Blender Python to inspect/import. Existing conversations
can use the reviewed `read_attached_file()` helper; newly created Codex
conversations also have the dedicated attachment reader. The queue clears after
accepted delivery and stays available on send failure. Attachments also work
with **Send Adjustment**, and Codex's queued files are not sent to Claude.

The status line at the top of the panel always says what the assistant is doing:
working (with the current step, such as Thinking, Reading the scene or Writing a
reply, and the elapsed time), waiting for your review or answer (highlighted), or
idle and ready for the next prompt.

When the assistant needs a decision it asks in the panel with clickable options.
Click one to answer; multi-choice questions toggle options, then **Send Selected**.
To answer something else, type it in the prompt box and click **Send Answer**.

Scene Python actions wait for **Apply** or **Decline** by default. **Review Python**
opens the proposed code in Blender's Text Editor, which also has an Assistant
sidebar. Auto Apply is optional and runs generated Python with Blender's normal
permissions. Keep review enabled for untrusted prompts. Undo can restore many
scene changes; external Python effects are not guaranteed to be undoable.

**Include Scene Context** sends a bounded summary of objects, selection, camera,
and scene settings. It does not automatically upload the blend file. Only the
selected backend receives prompts and scene data. Each provider has its own
saved conversation ID and runtime transcript. Switching providers does not
transfer the other provider's conversation.

The header shows the selected provider, its actual reported model, sign-in plan
when available, and reported allowance data. Claude shows its 5-hour and weekly
plan meters (plus any model-specific weekly limit) as percent left, read from the
same data as Claude Code's `/usage` on connect, after each reply and on
**Refresh Allowance**; rate-limit events from each reply keep them current.
**Usage Details** shows reset times and token use. Missing provider allowance or
token-balance fields are marked unavailable; Codex percentages are never displayed
as Claude allowance, and no exact remaining-token balance is invented. Claude
token totals cover the current conversation since connecting; reconnecting resets
that counter.

## Install

Build the installable ZIP with `python3 build_assistant_addon.py` from the
repository root. In Blender, choose **Preferences → Add-ons → Install from
Disk**, select the ZIP from `dist/`, and enable **Viewport Assistant**.
Users upgrading from Blender Assistant 2.x keep the same module and preferences.
To migrate an active Codex for Blender 1.x installation, install the new ZIP,
leave the new add-on disabled, and run `tools/migrate_codex_settings.py` from
Blender’s Text Editor. It transfers the Codex conversation ID, draft, display
settings, and in-memory transcript.

In add-on preferences set:

- **Codex executable**: your installed `codex` executable. Sign in with `codex login`.
- **Claude Code executable**: your installed `claude` executable. Sign in with
  `claude auth login`.
- **Python with Claude Agent SDK**: a Python environment with Anthropic's official
  `claude-agent-sdk` package. Install with `python -m venv .venv-assistant`, then
  `.venv-assistant/bin/python -m pip install claude-agent-sdk` (Windows uses
  `Scripts/python.exe`). This is separate from Blender's bundled Python.
- **Workspace**: an existing local project directory.

Credentials stay managed by the CLIs and OS credential storage. The add-on does
not request, copy, or save authentication tokens.

## Scope

This is a dedicated Blender assistant conversation per provider. It does not
attach to another application's live chat. Chat transcripts remain in memory;
**Open Full Conversation** copies the current provider's transcript into a Blender
Text datablock, which becomes part of the blend if saved. Opening another blend
disconnects the current backend to prevent a pending action reaching the wrong
scene. Disconnecting stops only the add-on's local client processes.

Scene and Python tools are shared between backends, including existing AI Scene
Director and Modal Cloud Render operators. A paid cloud render or file overwrite
requires an explicit user request. The Claude worker uses the official SDK with
the installed Claude CLI; no permission-bypass flag is used.

## Development and verification

The installable ZIP contains the add-on source, this guide, and the GPL license.
Factory Blender tests cover reviewed/declined actions, scene-switch protection,
provider isolation, mid-task adjustments, UI method compatibility and cleanup.
Live integration tests run on an isolated factory cube and leave the user's open
scene untouched.

The original 2.2 release was verified on Blender 5.2.1 LTS with Codex CLI
0.162.1 and Claude Code 2.1.303 using Claude Agent SDK 0.2.168. Both providers
passed live streaming, reviewed
scene edits, real token reporting and mid-task adjustments. Claude additionally
passed conversation resume after reconnect and stopping a pending action without
applying it.

See [Codex App Server](https://developers.openai.com/codex/app-server/),
[Claude Agent SDK custom tools](https://code.claude.com/docs/en/agent-sdk/custom-tools),
[Claude Code CLI](https://code.claude.com/docs/en/cli-reference).

## License

This add-on is distributed under the GNU General Public License, version 3 or
any later version (`GPL-3.0-or-later`). The full license is included with the
source and in the installable ZIP.
