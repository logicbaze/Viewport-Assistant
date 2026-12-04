# Viewport Assistant

Chat with Codex or Claude Code inside Blender. Ask about your scene, review proposed Python edits, and apply them from the sidebar.

## Install

1. From the repository root, run `python3 build_assistant_addon.py`. It prints the path to the installable ZIP in `dist/`.
2. In Blender, open **Edit → Preferences → Add-ons → Install from Disk**, select the ZIP, and enable **Viewport Assistant**.
3. Install and sign in to the provider you want to use. For Codex, run `codex login`. For Claude Code, run `claude auth login` and install the Claude Agent SDK in a separate Python environment.
4. In the add-on preferences, choose the provider executable and a workspace folder. For Claude Code, also select the Python executable that has the SDK installed.
5. In the 3D Viewport, press **N**, open **Assistant**, choose your provider, and click **Connect / Reconnect**. Try “What is selected in my scene?” Then try “Move the selected cube up one unit” and review the proposed change.

The add-on declares Blender 4.1 as its minimum. The standalone package has been tested with Blender 5.3 on macOS. The build uses the Python standard library.

## Working with the assistant

Replies stream into the sidebar. You can adjust a task mid-turn, answer follow-up questions, and open proposed Python in Blender’s Text Editor. **Apply** runs that code with Blender’s permissions. Manual review is the default.

**Include Scene Context** sends a summary of the current scene to the selected provider. You can also attach files to a prompt. The two providers keep separate conversations. The add-on guide explains attachments, provider setup, conversation history, and usage meters. [Read the add-on guide](blender_assistant/README.md).

## Development

```sh
python3 -m unittest discover -s tests
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python tests/assistant_smoke.py
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python tests/assistant_files_smoke.py
python3 build_assistant_addon.py
python3 tests/package_smoke.py dist/viewport-assistant-2.2.1.zip
```

Use the full path to the Blender executable if `blender` is outside your shell’s PATH. The tests above use local fixtures. The separate `assistant_integration.py` and `assistant_files_integration.py` scripts make live provider requests and require a signed-in account.

Before sharing a release, these Gitleaks commands scan the full Git history and the contents of the built ZIP locally. Findings are redacted in the terminal.

```sh
gitleaks git --log-opts="--all --full-history" --redact=100 .
gitleaks dir --max-archive-depth 3 --redact=100 dist
```

The Git tags from `v1.0.0` through `v2.2.0` reconstruct the saved release archives. Version 1.x was called *Codex for Blender*. Version 2.0 added Claude Code, 2.1 added interactive questions and usage reporting, and 2.2 added Codex file attachments. The current release keeps the `blender_assistant` module ID so Blender can reuse existing 2.x preferences.

## License

Viewport Assistant is licensed under the GNU General Public License, version 3 or any later version (`GPL-3.0-or-later`). The provider CLIs and Claude Agent SDK are installed separately under their own terms. [Full license](LICENSE).
