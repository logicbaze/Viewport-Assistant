# Codex for Blender 1.1

Send prompts from Blender's **N sidebar → Codex**. Replies stream into the panel.
Codex can inspect the scene, propose Python actions, and use AI Scene Director or
Modal Cloud Render when installed. A Codex panel is also available in the Text
Editor so action review and the full conversation remain inside Blender.

## Install and use

1. Install `codex-for-blender-1.1.0.zip` via Preferences → Add-ons → Install from
   Disk, then enable **Codex for Blender**.
2. Install the official Codex CLI and sign in with `codex login` using ChatGPT.
   In the add-on preferences, set the **Codex executable** and **Workspace**.
   The executable should be the `codex` file, not the Node or Python executable.
3. Open the 3D viewport sidebar (`N`) → **Codex** and click **Connect to Codex**.
   Type a prompt or paste one with **Paste**, then click **Send Prompt**.
   The prompt editor shows eight lines and supports multiline text on Blender
   5.2.1. Older versions without the native textbox use a larger single-line field.
   While a task runs, the button becomes **Send Adjustment**. Follow-ups are
   delivered into that same running task, using Codex's `turn/steer` API. You can
   send more than one adjustment. If an older scene action is awaiting review,
   sending an adjustment withdraws it so Codex can propose a revised action.
   Revised actions require review for the remainder of that turn, including
   when automatic actions had been enabled. An unsuccessful delivery restores
   the adjustment if the editor is empty and preserves any newer draft.
4. A scene action waits for **Apply** or **Decline**. **Review Python** opens the
   proposed code in Blender's Text Editor. Applied actions support Blender Undo;
   Python/file/external effects are not guaranteed to be undoable. Leave **Auto
   Apply Scene Actions** off to review each action. Enabling it runs generated
   Python with Blender's full permissions and should only be used for trusted
   prompts/workflows. No shell or external MCP tools are inherited by this client.

Try: “Switch AI Director to Cobalt and update the lighting,” “Rotate the selected
object 30 degrees around Z,” or “Explain the active camera settings.” Explicitly
request a cloud render when you want Codex to start a billable Modal job.

**Include Scene Context** sends a bounded summary of object names, types,
transforms, selection, camera and scene settings with the prompt. It never
uploads the `.blend` automatically. Dynamic scene inspection is available when
Codex needs a fresh summary. Credentials remain managed by Codex; the add-on does
not read or store authentication tokens.

## Models and usage

- **Model in use** comes from the app-server's session configuration and accepted
  model selection. Server model-reroute events update it. The model dropdown uses
  Codex's catalog; a completed turn confirms account access to that model.
- **Plan allowance** uses the server's actual remaining percentages and reset
  timestamps. All reported metering buckets/windows are kept, and the panel
  displays up to six windows. Refresh to get a new snapshot. Missing allowance
  data is shown as unavailable, rather than as zero or unlimited.
- **Conversation tokens used** and **Last request tokens** are server-reported
  input/output token counts, including cached input. They are not a remaining
  plan allowance or a monetary charge. Context-window size is shown separately.
- Codex does not expose an exact remaining-plan-token total through these
  endpoints. The panel says **Exact plan tokens left: not provided by Codex**.
  It does not convert a percentage into a made-up token balance.

The add-on uses your existing ChatGPT-backed Codex sign-in and its own persistent
**Blender conversation**. It does not attach to another application's currently
running chat. Its conversation ID is stored in Blender's add-on preferences.
Disconnect/reconnect resumes that conversation; **New Blender Conversation**
starts another. Opening another `.blend` disconnects the active client so a
pending action cannot accidentally run in the new scene. Stop interrupts the
active Codex turn; disconnect/unload closes only this add-on's app-server process.

Replies remain in panel memory (last 100 messages). **Open Full Conversation**
copies this runtime transcript into a Blender Text datablock, which will be saved
if you save the `.blend`. This is not an importer for older conversation history;
Codex resumes that server-side context even when the panel transcript is empty.

## Verification and compatibility

Tested with Blender 5.2.1 and Codex CLI 0.162.1 on macOS. Requires Blender 4.1+
and a recent Codex CLI exposing experimental dynamic tools in App Server. Earlier
Blender/CLI versions have not been tested. No additional Python packages or API
keys are required. The Codex executable's sibling directory is added to the child
process PATH so NVM's matching Node executable works when launched from Blender.

Tests include stdio request/response dispatch, disconnect handling, real quota
percentages, multiple allowance windows, safe command configuration, registration,
and a real Codex prompt in factory-startup Blender. The live test inspected the
scene, proposed a custom-property edit to an existing cube, waited for review,
applied it, streamed a confirming reply, and reported token use. It did not touch
the user's working scene.

References: [Codex App Server](https://learn.chatgpt.com/docs/app-server), including
account/rateLimits/read, thread/tokenUsage/updated, model/list and dynamic tools.
