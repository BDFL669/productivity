# Productivity Tracker & Build-in-Public Tweet Generator

A lightweight Windows desktop utility that quietly tracks your active work windows, serves a local productivity dashboard, and uses AI (via OpenRouter) to turn your daily coding activity into ready-to-post tweet drafts.

---

## Features

* **Automatic Activity Tracking:** Logs active window titles, apps, and browser URLs into a local SQLite database (`time_tracker.db`).
* **Privacy-First Filtering:** Automatically ignores sensitive pages (passwords, banking, logins, tokens, private dashboards) so confidential information never leaves your machine.
* **Local Web Dashboard:** View your daily work hours and category breakdowns locally in your browser (`http://localhost:8765`).
* **AI Tweet Drafts:** Summarizes your daily coding sessions into 3 tailored drafts (*Build in Public*, *Lesson or Tip*, and *Conversation Starter*) complete with relevant developer hashtags under 280 characters.
* **Zero-Config First Launch:** Prompts for your API key via a native Windows popup on first run and saves it locally.

---

## Quick Start (Windows `.exe`)

1. **Download & Extract:** Place `Productivity.exe` inside its own dedicated folder (for example, `C:\Users\YourName\Productivity\`). *Avoid placing it directly on your Desktop so database and log files stay neatly organized inside the folder.*
2. **Get a Free OpenRouter API Key:**
   * Sign up or log in at [openrouter.ai/keys](https://openrouter.ai).
   * Create a new API key and copy it.
3. **Launch the App:**
   * Double-click `Productivity.exe`.
   * *(If Windows Defender SmartScreen appears on first launch, click **More info** → **Run anyway**).*
   * Paste your OpenRouter API key into the setup popup window and click **OK**.
4. **Access the Tray & Dashboard:**
   * Look for the tracker icon in your Windows System Tray (bottom-right taskbar) to open the dashboard or generate today's tweet drafts.

### Optional: Auto-Start on Windows Login
1. Right-click `Productivity.exe` and select **Send to → Desktop (create shortcut)**.
2. Press `Win + R`, type `shell:startup`, and press **Enter**.
3. Move or copy the shortcut into that Startup folder.

---

## Running from Source (For Developers)

### Prerequisites
* Windows 10/11
* Python 3.11+

### Setup
```powershell
git clone https://github.com
cd productivity-tracker

python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### Run Locally
```powershell
python prod.pyw
```

### Build Standalone `.exe`
```powershell
.\.venv\Scripts\python.exe -m PyInstaller --onefile --noconsole --icon=tracker.ico --name="Productivity" --add-data "tracker.ico;." --collect-all tkinter --collect-all psutil --collect-all pywinauto --collect-all pystray --collect-all pywin32 --collect-all PIL --hidden-import=win32gui --hidden-import=win32process --hidden-import=win32api --hidden-import=pywintypes prod.pyw
```
The compiled executable will appear in the `dist/` folder.

---

## Configuration & Files

All runtime files are stored in the same directory as `Productivity.exe`:

| File / Folder | Description |
| :--- | :--- |
| `llm_key.txt` | Stores your OpenRouter API key. Delete or edit this file to update your key. |
| `time_tracker.db` | Local SQLite database containing your logged activity. |
| `tweets/` | Output folder containing daily generated tweet drafts (`tweets_YYYY-MM-DD.json`). |

### Environment Variable Overrides (Optional)
* `LLM_API_KEY`: Override `llm_key.txt` with an environment variable.
* `LLM_MODEL`: Specify a custom OpenRouter model slug (defaults to free-tier models).
* `LLM_API_URL`: Point to a custom OpenAI-compatible endpoint (e.g., local Ollama).

---

## License

MIT License. Feel free to fork, modify, and build upon this project.
