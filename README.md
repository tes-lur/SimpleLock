# SimpleLock

SimpleLock is a Windows-only Tkinter lock-screen overlay with a blurred
desktop background and an optional live visible region. After unlocking,
SimpleLock stays running in its control window so it can relock after idle.

## Download

Download the latest Windows executable from the
[GitHub Releases](https://github.com/tes-lur/SimpleLock/releases) page.
The `.exe` is packaged from `lockscreen.py` with PyInstaller using
`SimpleLock.spec`.

## Run

Install Pillow, then run `python lockscreen.py` on Windows:

```powershell
python -m pip install pillow
python lockscreen.py
```

On first run, set and confirm a password, choose a visible region, and the
locked password card appears in the same session. After unlocking, use the
control window to change settings, lock immediately, or exit SimpleLock.

## Configuration

Configuration is stored at `%APPDATA%\SimpleLock\config.json`. The optional
`seed_color` setting controls the Material You-inspired dark color palette.
Use a six-digit RGB hex color; the default is `#6750A4`. For example:

```json
{
  "seed_color": "#6750A4"
}
```

Add or edit this key in the existing config file; do not replace the generated
password record. Changing `seed_color` takes effect the next time SimpleLock
launches. Existing password and visible-region settings remain in the same
config file.

The control window also provides:

- Idle auto-lock timeout (default 10 minutes; set to 0 to disable).
- Start with Windows (enabled by default; uses the current user's Windows
  startup registry entry).
- Optional recovery-PIN protection for password resets. The default reset
  does not require the old password; when PIN protection is enabled, a valid
  recovery PIN is required. The PIN is stored as a PBKDF2 hash.
- Palette seed picker and preview, high-contrast colors, larger text, and a
  password visibility option.
- Visible-region presets that can be saved, applied, and removed.

SimpleLock is an app overlay, not the Windows secure lock screen. Use Windows'
built-in lock while unlocked for stronger system-level protection.

The emergency exit shortcut while locked is **Ctrl+Alt+Shift+Q**.

## License

SimpleLock is released under the [MIT License](LICENSE).
