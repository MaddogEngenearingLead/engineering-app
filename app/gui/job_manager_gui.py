"""Tkinter Job Manager: dashboard, new-job and BOM review screens (local, no login).

Launch with: python -m app.gui

"Create Job" creates <uploads>/<job number>.json and copies the P&ID and scope
into <uploads>/<job number>/pid and /scope. Clicking a job (or its Regenerate
BOM button) runs the BOM scan in the background with a progress bar; the
finished BOM is linked next to the job.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from tkinterdnd2 import DND_FILES, TkinterDnD

from app.job_manager import JobManager
from app.gui.review_window import LocationViewer, ReviewWindow
from app.gui.scrolling import ScrollFrame
from app.gui.help_content import HELP_SECTIONS, PROVIDER_HELP, provider_guidance
from app.services.job_scan import load_current_clarification, run_job_scan
from app.services.review_questions import build_questions
from app.services.scope_work import approve_scope_draft, load_scope_draft
from app.services.updater import (
    UpdateInfo, apply_update, can_self_update, check_for_update, check_for_update_status, cleanup_update,
    download_update,
)
from app.version import (
    APP_NAME,
    __version__,
    __build_date__,
    PUBLISHER,
    REPOSITORY_NAME,
)
from app.services import ai_review

PORTABLE_DIR_NAME = "Jobs"


def _on_removable_drive(path: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        root = path.resolve().anchor
        return ctypes.windll.kernel32.GetDriveTypeW(root) == 2  # DRIVE_REMOVABLE
    except Exception:
        return False


def portable_upload_dir() -> Path | None:
    """A `Jobs` folder next to the exe, used when the exe runs from a USB drive (or the
    user created that folder). Jobs then travel with the program."""
    if not getattr(sys, "frozen", False) or sys.platform == "darwin":
        return None
    exe_dir = Path(sys.executable).resolve().parent
    jobs = exe_dir / PORTABLE_DIR_NAME
    if jobs.is_dir() or _on_removable_drive(exe_dir):
        try:
            jobs.mkdir(exist_ok=True)
            probe = jobs / ".write_test"
            probe.write_text("x")
            probe.unlink()
            return jobs
        except OSError:
            return None
    return None


def get_upload_dir() -> str:
    """UPLOAD_DIR env var, else a `Jobs` folder beside the exe when run from a USB drive
    (or when that folder exists), else a per-user folder when packaged, else backend/uploads."""
    env = os.environ.get("UPLOAD_DIR")
    if env:
        return env
    portable = portable_upload_dir()
    if portable:
        return str(portable)
    if getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return str(Path(base) / "EngineeringApp" / "uploads")
    return "backend/uploads"


def open_path(path: str) -> None:
    """Open a file with the OS default application."""
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def parse_dropped_files(tk_root, data: str) -> list[str]:
    """Split a tkdnd drop payload (handles paths with spaces) into paths."""
    return list(tk_root.tk.splitlist(data))


class JobManagerApp(TkinterDnD.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} v{__version__}")
        self.geometry("640x500")
        self.scroller = ScrollFrame(self, padx=20, pady=20)
        self.scroller.pack(side="bottom", fill="both", expand=True)
        self.body = self.scroller.body
        self.jobs = JobManager(get_upload_dir())
        self.running: set[str] = set()
        self.update_info: UpdateInfo | None = None
        self.updating = False
        self.update_status = ""

        self.settings = ai_review.load_settings()

        self.show_dashboard()
        threading.Thread(target=self._check_updates, daemon=True).start()
        from app.services.ollama_runtime import prepare_local_fallback

        prepare_local_fallback()
        
        self.after(500, self._show_welcome_if_needed)

    def clear_screen(self):
        for widget in self.body.winfo_children():
            widget.destroy()
        self._render_update_banner()

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def _check_updates(self):
        info = check_for_update()
        if info:
            self.after(0, lambda: self._on_update_found(info))

    def check_updates_manually(self):
        def work():
            info, message = check_for_update_status()
            def done():
                if info:
                    self.update_info = info
                    self.refresh_screen()
                messagebox.showinfo("Check for updates", message)
            self.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def _on_update_found(self, info: UpdateInfo):
        self.update_info = info
        self.refresh_screen()

    def refresh_screen(self):
        # Re-render the current screen so the banner appears
        # to avoid wiping what the user is typing.
        if hasattr(self, "username_entry") and self.username_entry.winfo_exists():
            self._render_update_banner()
        else:
            self.show_dashboard()

    def _render_update_banner(self):
        for widget in self.winfo_children():
            if getattr(widget, "is_update_banner", False):
                widget.destroy()
        if not self.update_info:
            return
        banner = tk.Frame(self, bg="#fff3cd", padx=8, pady=6)
        banner.is_update_banner = True
        text = f"Update available: v{self.update_info.version} (you have v{__version__})"
        tk.Label(banner, text=text, bg="#fff3cd").pack(side="left")
        if self.updating:
            tk.Label(banner, text=self.update_status or "Preparing...", bg="#fff3cd", fg="#b36b00").pack(side="right")
        elif can_self_update():
            tk.Button(banner, text="Update now", command=self.start_update,
                      relief="groove").pack(side="right")
        banner.pack(side="top", fill="x", padx=20, pady=(10, 0), before=self.scroller)

    def start_update(self):
        if self.updating or not self.update_info:
            return
        if self.running and not messagebox.askyesno(
            "Scan in progress", "A BOM scan is running and will be cancelled. Update anyway?"
        ):
            return
        self.updating = True
        self.update_status = "Preparing..."
        self._render_update_banner()
        info = self.update_info

        def work():
            previous = ""
            path = None

            def progress(stage: str, completed: int, total: int | None):
                nonlocal previous
                if total:
                    status = f"{stage}: {min(100, completed * 100 // total)}%"
                else:
                    status = f"{stage}: {completed // (1024 * 1024)} MB"
                if status != previous:
                    previous = status
                    self.after(0, lambda text=status: self._update_progress(text))

            try:
                path = download_update(info, progress=progress)
                apply_update(path, progress=progress)
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                if path is not None:
                    try:
                        cleanup_update(path)
                    except OSError as cleanup_exc:
                        message += f"\nCould not remove temporary update files: {cleanup_exc}"
                self.after(0, lambda message=message: self._update_failed(message))
                return
            self.after(0, self.destroy)

        threading.Thread(target=work, daemon=True).start()

    def _update_progress(self, status: str):
        if self.updating:
            self.update_status = status
            self._render_update_banner()

    def _update_failed(self, message: str):
        self.updating = False
        self._render_update_banner()
        messagebox.showerror("Update failed", f"Could not install the update: {message}")

    # ------------------------------------------------------------------
    # Dashboard
    # ------------------------------------------------------------------

    def show_dashboard(self):
        self.clear_screen()

        header = tk.Frame(self.body)
        header.pack(fill="x", pady=(0, 10))

        branding = tk.Frame(header)
        branding.pack(side="left")

        tk.Label(
            branding,
            text=APP_NAME,
            font=("Arial", 18, "bold")
        ).pack(anchor="w")

        tk.Label(
            branding,
            text=f"Version {__version__}",
            fg="#666666"
        ).pack(anchor="w")

        tk.Button(
            header,
            text="About",
            command=self.show_about_dialog,
            relief="groove"
        ).pack(side="right", padx=(0, 6))

        tk.Button(
            header,
            text="Submit Feedback",
            command=lambda: FeedbackWindow(self),
            relief="groove"
        ).pack(side="right", padx=(0, 6))

        tk.Button(header, text="AI settings", command=lambda: AISettingsWindow(self),
                relief="groove").pack(side="right", padx=(0, 6))

        tk.Button(header, text="Check for updates", command=self.check_updates_manually,
                relief="groove").pack(side="right")
        tk.Button(self.body, text="Open debug reports", command=self.open_debug_reports).pack(anchor="e")
        tk.Button(self.body, text="+ Start a New Job", command=self.open_new_job_window,
                  width=20, bg="#2196F3", fg="white").pack(pady=10)
        tk.Label(self.body, text="Your Jobs (click a job to generate its BOM):",
                 font=("Arial", 12, "bold")).pack(anchor="w", pady=(10, 5))
        jobs_frame = tk.Frame(self.body)
        jobs_frame.pack(fill="both", expand=True)

        jobs = self.jobs.list_jobs()
        if not jobs:
            tk.Label(jobs_frame, text="No jobs yet. Click '+ Start a New Job'.").pack(anchor="w")
        for meta in jobs:
            self._job_row(jobs_frame, meta)

    def _job_row(self, parent, meta: dict):
        number = meta.get("job_number") or meta.get("job_safe_name") or "?"
        # The job file (<uploads>/<job>.json) holds the latest BOM links.
        data = self.jobs._load_json(self.jobs.job_file_path(number)) or meta
        is_running = number in self.running

        row = tk.Frame(parent)
        row.pack(fill="x", anchor="w", pady=3)

        link = tk.Label(row, text=f"Job #{number}", fg="blue", cursor="hand2",
                        font=("Arial", 10, "underline"))
        link.pack(side="left")
        link.bind("<Button-1>", lambda _e, n=number: self.start_scan(n))

        if is_running:
            bar = ttk.Progressbar(row, mode="indeterminate", length=110)
            bar.pack(side="left", padx=(10, 4))
            bar.start(12)
            tk.Label(row, text="Generating BOM...", fg="#b36b00").pack(side="left")
            return

        status = data.get("bom_status")
        if status == "completed":
            tk.Label(row, text="  BOM:", fg="gray").pack(side="left")
            for key, label in (("bom_pdf", "PDF"),):
                path = data.get(key)
                if path and Path(path).is_file():
                    b = tk.Label(row, text=label, fg="#0a7d2c", cursor="hand2",
                                 font=("Arial", 10, "underline"))
                    b.pack(side="left", padx=(6, 0))
                    b.bind("<Button-1>", lambda _e, p=path: self._open(p))
        elif status == "needs_clarification":
            tk.Label(row, text="  Scan needs clarification", fg="#b36b00").pack(side="left")
            tk.Button(row, text="Choose pages", relief="groove",
                      command=lambda n=number: self.choose_pages(n)).pack(side="left", padx=6)
            tk.Button(row, text="View drawing issues", relief="groove",
                      command=lambda n=number: self.review_scan_issues(n)).pack(side="left", padx=6)
        elif status == "needs_scope_review":
            tk.Label(row, text="  Scope review needed", fg="#b36b00").pack(side="left")
            tk.Button(row, text="Review scope", relief="groove",
                      command=lambda n=number: self.review_scope(n)).pack(side="left", padx=6)
        elif status == "scope_approved":
            tk.Label(row, text="  Scope approved; regenerate BOM", fg="#b36b00").pack(side="left")
        elif status == "error":
            tk.Label(row, text="  BOM failed", fg="red").pack(side="left")

        if status == "completed":
            tk.Button(row, text="Review / clarify", relief="groove",
                      command=lambda n=number: self.open_review(n)).pack(side="right", padx=(0, 6))
        tk.Button(row, text="Regenerate BOM", command=lambda n=number: self.start_scan(n),
                  relief="groove").pack(side="right")
        tk.Button(row, text="Delete job", command=lambda n=number: self.delete_job(n),
                  relief="groove").pack(side="right", padx=(0, 6))

    def delete_job(self, job_number: str):
        safe = self.jobs._sanitize_job_number(job_number)
        if any(self.jobs._sanitize_job_number(n) == safe for n in self.running):
            messagebox.showwarning("Delete job", "Wait for the BOM scan to finish before deleting this job.",
                                   parent=self)
            return
        if not messagebox.askyesno(
            "Delete job",
            f"Permanently delete job {job_number} and its stored P&ID, scope, BOM exports and review data?\n\n"
            "This cannot be undone. Original files outside the job folder are not deleted.",
            parent=self,
        ):
            return
        for window in self.winfo_children():
            if getattr(window, "job_number_for_delete", None) == job_number:
                window.destroy()
        try:
            self.jobs.delete_job(job_number)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Delete job", f"Could not completely delete job {job_number}: {exc}", parent=self)
        self.show_dashboard()

    def _open(self, path: str):
        try:
            open_path(path)
        except Exception as exc:
            messagebox.showerror("Error", f"Could not open {path}: {exc}")

    def show_about_dialog(self):
        messagebox.showinfo(
            f"About {APP_NAME}",
            (
                f"{APP_NAME}\n\n"
                f"Version: {__version__}\n"
                f"Build Date: {__build_date__}\n"
                f"Publisher: {PUBLISHER}\n"
                f"Repository: {REPOSITORY_NAME}"
            ),
            parent=self,
        )

    def _show_welcome_if_needed(self):
        if self.settings.get("welcome_shown", False):
            return

        HelpWindow(self, "Welcome")

        self.settings["welcome_shown"] = True
        ai_review.save_settings(self.settings)
        # ------------------------------------------------------------------
        # Background scan
        # ------------------------------------------------------------------
    def open_review(self, job_number: str):
        window = ReviewWindow(self, self.jobs, job_number, on_saved=self.show_dashboard)
        window.job_number_for_delete = job_number

    def review_scan_issues(self, job_number: str):
        review = load_current_clarification(self.jobs, job_number)
        if not review:
            messagebox.showinfo("Drawing issues", "No scan issues are available.", parent=self)
            return
        flags = review.get("result", {}).get("questions", [])
        questions = build_questions([{**f, "severity": f.get("severity", "review")} for f in flags], [])
        questions = [q for q in questions if q.get("locations")]
        if not questions:
            messagebox.showinfo("Drawing issues", "No drawing locations are available for these issues.",
                                parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.job_number_for_delete = job_number
        dialog.title(f"Drawing issues - Job #{job_number}")
        tk.Label(dialog, text="Select an issue to inspect its drawing location.").pack(anchor="w", padx=10, pady=5)
        listing = tk.Listbox(dialog, width=100, height=min(10, len(questions)))
        listing.pack(fill="both", expand=True, padx=10, pady=5)
        for q in questions:
            listing.insert("end", q["question"])
        listing.selection_set(0)

        def show():
            selection = listing.curselection()
            if not selection:
                return
            q = questions[selection[0]]
            try:
                LocationViewer(dialog, review["pid_file"], q["title"], q["locations"], question=q)
            except Exception as exc:
                messagebox.showerror("Drawing issues", f"Could not open the drawing: {exc}", parent=dialog)

        tk.Button(dialog, text="Show on drawing", command=show).pack(pady=5)

    def review_scope(self, job_number: str):
        try:
            draft = load_scope_draft(self.jobs, job_number)
        except (ValueError, OSError) as exc:
            messagebox.showerror("Scope review", str(exc), parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.job_number_for_delete = job_number
        dialog.title(f"Review proposed scope - Job #{job_number}")
        dialog.geometry("800x600")
        scope_notice = ("This is an extractive evidence list, not an authored scope. "
                        "Reorganize and confirm the intended work against the project documents."
                        if draft.get("generation_method") == "extractive" else
                        "Edit and approve the scope before it is saved. Drawing notes and listed "
                        "items are evidence, not proof of authorized work; verify each statement and reference "
                        "against the full drawing package and project requirements.")
        tk.Label(dialog, text=scope_notice,
                 wraplength=760, justify="left").pack(fill="x", padx=12, pady=10)
        if draft.get("generation_warning"):
            tk.Label(dialog, text=draft["generation_warning"], fg="#9a4d00",
                     wraplength=760, justify="left").pack(fill="x", padx=12, pady=(0, 6))
        text = tk.Text(dialog, wrap="word")
        text.pack(fill="both", expand=True, padx=12, pady=5)
        text.insert("1.0", draft["text"])
        buttons = tk.Frame(dialog)
        buttons.pack(fill="x", padx=12, pady=10)

        def approve():
            try:
                approve_scope_draft(self.jobs, job_number, text.get("1.0", "end"))
            except (ValueError, OSError) as exc:
                messagebox.showerror("Scope review", str(exc), parent=dialog)
                return
            dialog.destroy()
            self.start_scan(job_number, draft.get("demo_pages") or None,
                            draft.get("new_work_pages") or None)

        tk.Button(buttons, text="Approve and generate scope", command=approve).pack(side="right")
        tk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)

    def choose_pages(self, job_number: str):
        demo = simpledialog.askstring(
            "Demo pages", "Which page numbers are DEMOLITION drawings? (e.g. 2,3)", parent=self)
        new = simpledialog.askstring(
            "New work pages", "Which page numbers are NEW CONSTRUCTION drawings? (e.g. 4,5)", parent=self)
        try:
            demo_pages = [int(x) for x in (demo or "").replace(" ", "").split(",") if x]
            new_pages = [int(x) for x in (new or "").replace(" ", "").split(",") if x]
        except ValueError:
            messagebox.showerror("Pages", "Please enter page numbers separated by commas.")
            return
        if demo_pages or new_pages:
            self.start_scan(job_number, demo_pages or None, new_pages or None)

    def start_scan(self, job_number: str, demo_pages=None, new_pages=None):
        if job_number in self.running:
            return
        self.running.add(job_number)
        self.show_dashboard()

        def work():
            outcome = run_job_scan(self.jobs, job_number, demo_pages, new_pages)
            self.after(0, lambda: self._scan_done(job_number, outcome))

        threading.Thread(target=work, daemon=True).start()

    def _scan_done(self, job_number: str, outcome: dict):
        self.running.discard(job_number)
        self.show_dashboard()
        status = outcome.get("status")
        if status == "completed":
            self.open_review(job_number)
            return
        if status == "needs_scope_review":
            self.review_scope(job_number)
            return
        title = "BOM needs review" if status == "needs_clarification" else "BOM failed"
        report = outcome.get("diagnostic_path")
        message = f"Job {job_number}: {outcome.get('message')}"
        if report:
            if messagebox.askyesno(title, message + "\n\nA debug report was saved. Save a copy to share?",
                                   parent=self):
                self.save_debug_report(Path(report))
        else:
            messagebox.showwarning(title, message)

    def open_debug_reports(self):
        from app.services.diagnostics import error_directory

        directory = error_directory(self.jobs.base_dir)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            open_path(str(directory.resolve()))
        except OSError as exc:
            messagebox.showerror("Debug reports", f"Could not open debug reports: {exc}", parent=self)

    def save_debug_report(self, source: Path):
        target = filedialog.asksaveasfilename(
            parent=self, title="Save debug report", initialfile=source.name,
            defaultextension=".json", filetypes=[("JSON report", "*.json")])
        if target:
            try:
                if Path(target).resolve() != source.resolve():
                    shutil.copyfile(source, target)
            except OSError as exc:
                messagebox.showerror("Debug reports", f"Could not save debug report: {exc}", parent=self)

    def open_new_job_window(self, job_number: str = "", files: dict | None = None):
        NewJobWindow(self, job_number=job_number, files=files)


class AISettingsWindow(tk.Toplevel):
    """Configure the required AI provider."""

    def __init__(self, parent):
        super().__init__(parent)
        from app.services import ai_review

        self.ai = ai_review
        self.settings = ai_review.load_settings()
        self.title("AI settings")
        self.geometry("760x900")
        self.scroller = ScrollFrame(self, padx=20, pady=20)
        self.scroller.pack(fill="both", expand=True)
        self.body = self.scroller.body
        tk.Label(self.body, text=(
            "AI is required for every scan. The selected provider is tried first; "
            "bundled local Ollama is used only if it is unavailable or fails. "
            "Ollama starts automatically and downloads its model on first launch."),
            justify="left", wraplength=600).pack(anchor="w")
        self._build_local_model_controls()
        tk.Label(self.body, text="Provider:").pack(anchor="w", pady=(12, 0))
        self.labels = {cls.label: name for name, cls in ai_review.PROVIDERS.items()}
        self.provider = ttk.Combobox(self.body, values=list(self.labels), state="readonly", width=44)
        current = next((l for l, n in self.labels.items() if n == self.settings.get("provider")),
                       next(iter(self.labels)))
        self.provider.set(current)
        self.provider.pack(anchor="w")
        self.active_provider = self.labels[current]
        tk.Label(self.body, text="API key (optional; local Ollama is the fallback):"
                 ).pack(anchor="w", pady=(12, 0))
        self.key = tk.Entry(self.body, width=48, show="*")
        self.key.insert(0, self.settings.get("api_key", ""))
        self.key.pack(anchor="w")
        tk.Label(self.body, text="Vision-capable model (leave blank for the provider default):"
                 ).pack(anchor="w", pady=(12, 0))
        self.model = tk.Entry(self.body, width=48)
        self.model.insert(0, (self.settings.get("models") or {}).get(self.settings.get("provider"), ""))
        self.model.pack(anchor="w")
        tk.Label(self.body, text="Custom OpenAI-compatible HTTPS base URL (include /v1):").pack(anchor="w", pady=(12, 0))
        self.base_url = tk.Entry(self.body, width=48)
        self.base_url.insert(0, (self.settings.get("base_urls") or {}).get(self.active_provider, ""))
        self.base_url.pack(anchor="w")
        self.guidance = tk.Label(self.body, justify="left", anchor="w", wraplength=600, fg="#333")
        self.guidance.pack(fill="x", pady=(12, 0))
        links = tk.Frame(self.body)
        links.pack(anchor="w")
        self.key_link = tk.Button(links, text="Open API key page", command=lambda: self._open_help_link(1))
        self.key_link.pack(side="left", padx=(0, 6))
        self.models_link = tk.Button(links, text="Open model catalog", command=lambda: self._open_help_link(2))
        self.models_link.pack(side="left")
        self._set_endpoint_state()
        self.provider.bind("<<ComboboxSelected>>", self._change_provider)
        tk.Label(self.body, justify="left", fg="#555", text=(
            "A configured provider is tried before local Ollama. Leave the key blank to use Ollama locally.\n"
            "ChatGPT uses an OpenAI API key; ChatGPT subscriptions do not include API access.\n"
            "Grok, Groq, Mistral, OpenRouter and Together require a model ID.\n"
            "When the selected provider is used, drawing pages, scope and BOM data are sent to it.\n"
            "AI-transcribed BOM rows are provisional and must be checked.")
        ).pack(anchor="w", pady=(10, 0))
        row = tk.Frame(self.body)
        row.pack(anchor="e", pady=(14, 0))
        tk.Button(row, text="Help", command=lambda: HelpWindow(self, "AI setup"), width=10).pack(side="left")
        tk.Button(row, text="Cancel", command=self.destroy, width=10).pack(side="right", padx=(6, 0))
        tk.Button(row, text="Save", command=self.save, width=10, bg="#2196F3", fg="white").pack(side="right")

    def _build_local_model_controls(self):
        from app.services.ollama_config import SUPPORTED_VISION_MODELS

        section = ttk.LabelFrame(self.body, text="Local Ollama vision model", padding=10)
        section.pack(fill="x", pady=(14, 4))
        self.local_model = tk.StringVar(value=self.settings.get("ollama_model", "qwen3-vl:4b"))
        ttk.Combobox(section, textvariable=self.local_model, values=SUPPORTED_VISION_MODELS,
                     state="readonly", width=28).grid(row=0, column=0, sticky="w")
        self.model_status = tk.Label(section, text="Installed models have not been checked.",
                                     justify="left", anchor="w", wraplength=650)
        self.model_status.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 2))
        self.hardware_status = tk.Label(section, text="Hardware capability has not been analyzed.",
                                        justify="left", anchor="w", wraplength=650)
        self.hardware_status.grid(row=2, column=0, columnspan=3, sticky="w", pady=2)
        self.recommendation_status = tk.Label(section, text="", justify="left", anchor="w",
                                              wraplength=650)
        self.recommendation_status.grid(row=3, column=0, columnspan=3, sticky="w", pady=(2, 6))
        self.model_progress = ttk.Progressbar(section, mode="determinate", maximum=100, length=360)
        self.model_progress.grid(row=4, column=0, columnspan=3, sticky="w")
        self.model_action_status = tk.Label(section, text="", justify="left", anchor="w")
        self.model_action_status.grid(row=5, column=0, columnspan=3, sticky="w", pady=(2, 4))
        self.verify_ai_findings = tk.BooleanVar(
            value=bool(self.settings.get("ai_review_verification_enabled", False)))
        ttk.Checkbutton(
            section,
            text="Run an optional second AI pass to flag disagreements (may increase latency and API cost)",
            variable=self.verify_ai_findings,
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(2, 6))
        buttons = ttk.Frame(section)
        buttons.grid(row=7, column=0, columnspan=3, sticky="w")
        ttk.Button(buttons, text="Refresh models", command=self._refresh_local_models).pack(side="left")
        ttk.Button(buttons, text="Analyze system", command=self._analyze_local_hardware).pack(side="left", padx=4)
        ttk.Button(buttons, text="Install selected", command=self._install_local_model).pack(side="left", padx=4)
        ttk.Button(buttons, text="Test selected", command=self._test_local_model).pack(side="left", padx=4)
        self._analyze_local_hardware()
        if self.settings.get("ollama_fallback_enabled", True):
            self._refresh_local_models()
        else:
            self.model_status.configure(text="Local fallback is disabled; refresh is available on request.")

    def _local_action(self, title, action, finished):
        self.model_action_status.configure(text=title)
        self.model_progress.configure(value=0)

        def work():
            try:
                result = action()
                error = None
            except Exception as exc:
                result, error = None, str(exc)
            try:
                self.after(0, lambda: finished(result, error))
            except tk.TclError:
                pass

        threading.Thread(target=work, name="ollama-settings", daemon=True).start()

    def _refresh_local_models(self):
        from app.services.ollama_runtime import installed_models

        def finished(models, error):
            if error:
                self.model_status.configure(text=f"Could not list installed models: {error}")
                return
            installed = set(models)
            from app.services.ollama_config import SUPPORTED_VISION_MODELS
            lines = ["Installed models:"] + [
                f"{'✓' if model in installed else '✗'} {model}"
                for model in SUPPORTED_VISION_MODELS
            ]
            self.model_status.configure(text="\n".join(lines))

        self._local_action("Checking installed models...", installed_models, finished)

    def _analyze_local_hardware(self):
        from app.services.ollama_management import analyze_hardware, recommendations

        def finished(hardware, error):
            if error:
                self.hardware_status.configure(text=f"Hardware analysis failed: {error}")
                return
            self.hardware_status.configure(text=(
                f"CPU: {hardware['cpu']} ({hardware['cores']} cores / {hardware['threads']} threads)\n"
                f"RAM: {hardware['ram_gb']} GB total / {hardware['available_ram_gb']} GB available\n"
                f"GPU: {hardware['gpu']} ({hardware['gpu_vendor']}); VRAM: {hardware['vram_gb']} GB"
            ))
            rows = recommendations(hardware)
            selected = self.local_model.get()
            self.recommendation_status.configure(text="Model guidance (approximate; actual speed varies):\n" +
                "\n".join(
                    f"{'▶ ' if row['model'] == selected else ''}{row['model']}: {row['status']} — "
                    f"{row['speed']}, {row['accuracy']} accuracy; best for {row['best_for']}"
                    for row in rows
                ))

        self._local_action("Analyzing hardware...", analyze_hardware, finished)

    def _install_local_model(self):
        from app.services.ollama_runtime import install_model

        model = self.local_model.get()

        def action():
            def progress(_model, completed, total):
                percent = int(completed * 100 / total) if total else 0
                try:
                    self.after(0, lambda: (
                        self.model_progress.configure(value=percent),
                        self.model_action_status.configure(
                            text=f"Downloading {model}: {completed / 1e9:.2f} / {total / 1e9:.2f} GB")
                    ))
                except tk.TclError:
                    pass
            install_model(model, progress)
            return model

        def finished(installed, error):
            if error:
                self.model_action_status.configure(text=f"Installation failed: {error}")
                messagebox.showerror("Ollama model installation", error, parent=self)
                return
            self.model_progress.configure(value=100)
            self.model_action_status.configure(text=f"{installed} installed.")
            self._refresh_local_models()

        self._local_action(f"Installing {model}...", action, finished)

    def _test_local_model(self):
        from app.services.ollama_runtime import validate_model

        model = self.local_model.get()

        def finished(description, error):
            if error:
                self.model_action_status.configure(text=f"Model test failed: {error}")
                messagebox.showerror("Ollama model test", error, parent=self)
                return
            self.model_action_status.configure(text=f"PASS — image response: {description}")
            messagebox.showinfo("Ollama model test", f"{model} passed the image/JSON test.", parent=self)

        self._local_action(f"Testing {model}...", lambda: validate_model(model), finished)

    def _remember_fields(self):
        for field, value in (("api_keys", self.key.get()), ("models", self.model.get()),
                             ("base_urls", self.base_url.get())):
            values = dict(self.settings.get(field) or {})
            if value.strip():
                values[self.active_provider] = value.strip()
            else:
                values.pop(self.active_provider, None)
            self.settings[field] = values

    def _change_provider(self, _event=None):
        self._remember_fields()
        self.active_provider = self.labels[self.provider.get()]
        self.base_url.configure(state="normal")
        for widget, field in ((self.key, "api_keys"), (self.model, "models"), (self.base_url, "base_urls")):
            widget.delete(0, "end")
            widget.insert(0, (self.settings.get(field) or {}).get(self.active_provider, ""))
        self._set_endpoint_state()

    def _set_endpoint_state(self):
        self.base_url.configure(state="normal" if self.active_provider == "openai_compatible" else "disabled")
        self.guidance.configure(text=provider_guidance(self.active_provider, self.ai.PROVIDERS[self.active_provider]))
        for button, url in zip((self.key_link, self.models_link), PROVIDER_HELP[self.active_provider][1:]):
            button.configure(state="normal" if url else "disabled")

    def _open_help_link(self, index: int):
        url = PROVIDER_HELP[self.active_provider][index]
        if url and not webbrowser.open(url):
            messagebox.showwarning("Help", f"Could not open your browser. Visit:\n{url}", parent=self)

    def save(self):
        key = self.key.get().strip()
        if key and self.active_provider == "openai_compatible" and (
                not self.model.get().strip() or not self.base_url.get().strip()):
            messagebox.showwarning("AI settings", "Enter a model and HTTPS base URL for this provider.", parent=self)
            return
        if key and issubclass(self.ai.PROVIDERS[self.active_provider],
                      self.ai.VisionEndpointProvider) and not self.model.get().strip():
            messagebox.showwarning("AI settings", "Enter a vision-capable model ID for this provider.", parent=self)
            return
        self._remember_fields()
        self.settings.update(enabled=True, api_key=key, provider=self.active_provider,
                             ollama_model=self.local_model.get(),
                             ai_review_verification_enabled=bool(self.verify_ai_findings.get()))
        self.ai.save_settings(self.settings)
        self.destroy()


class HelpWindow(tk.Toplevel):
    def __init__(self, parent, selected: str = "Getting started"):
        super().__init__(parent)
        self.title("Help")
        self.geometry("720x580")
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=12)
        for title, text in HELP_SECTIONS.items():
            frame = ScrollFrame(self.tabs, padx=15, pady=15)
            self.tabs.add(frame, text=title)
            tk.Label(frame.body, text=text, justify="left", anchor="nw", wraplength=620).pack(fill="both", expand=True)
            if title == selected:
                self.tabs.select(frame)

class FeedbackWindow(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)

        self.title("Submit Feedback")
        self.geometry("950x800")

        self.scroller = ScrollFrame(self, padx=20, pady=20)
        self.scroller.pack(fill="both", expand=True)

        self.body = self.scroller.body

        tk.Label(
            self.body,
            text="Engineering App Evaluation Form",
            font=("Arial", 16, "bold")
        ).pack(anchor="w", pady=(0, 10))

        tk.Label(self.body, text="User Name *").pack(anchor="w")
        self.user_name = tk.Entry(self.body, width=60)
        self.user_name.pack(anchor="w", pady=(0, 10))

        tk.Label(self.body, text="Company *").pack(anchor="w")
        self.company = tk.Entry(self.body, width=60)
        self.company.pack(anchor="w", pady=(0, 10))

        tk.Label(self.body, text="Department").pack(anchor="w")
        self.department = tk.Entry(self.body, width=60)
        self.department.pack(anchor="w", pady=(0, 20))

        tk.Label(self.body, text="Most Useful Feature").pack(anchor="w")
        self.most_useful_feature = tk.Text(self.body, height=3, width=90)
        self.most_useful_feature.pack(fill="x", pady=(0, 10))

        tk.Label(self.body, text="Biggest Issue").pack(anchor="w")
        self.biggest_issue = tk.Text(self.body, height=3, width=90)
        self.biggest_issue.pack(fill="x", pady=(0, 10))

        tk.Label(self.body, text="Requested Enhancements").pack(anchor="w")
        self.requested_enhancements = tk.Text(self.body, height=4, width=90)
        self.requested_enhancements.pack(fill="x", pady=(0, 10))

        tk.Label(self.body, text="Additional Comments").pack(anchor="w")
        self.additional_comments = tk.Text(self.body, height=5, width=90)
        self.additional_comments.pack(fill="x", pady=(0, 20))

        ratings_frame = tk.LabelFrame(
            self.body,
            text="Ratings (1-10)"
        )
        ratings_frame.pack(fill="x", pady=(0, 20))

        self.pid_processing = tk.IntVar(value=5)
        self.scope_analysis = tk.IntVar(value=5)
        self.bom_generation = tk.IntVar(value=5)
        self.drawing_review = tk.IntVar(value=5)
        self.overall_experience = tk.IntVar(value=5)

        rating_fields = [
            ("P&ID Processing", self.pid_processing),
            ("Scope Analysis", self.scope_analysis),
            ("BOM Generation", self.bom_generation),
            ("Drawing Review", self.drawing_review),
            ("Overall Experience", self.overall_experience),
        ]

        for row, (label, variable) in enumerate(rating_fields):

            tk.Label(
                ratings_frame,
                text=label,
                width=20,
                anchor="w"
            ).grid(row=row, column=0, sticky="w", padx=10, pady=5)

            rating_row = tk.Frame(ratings_frame)
            rating_row.grid(row=row, column=1, sticky="w")

            for value in range(1, 11):

                item = tk.Frame(rating_row)
                item.pack(side="left", padx=2)

                tk.Label(
                    item,
                    text=str(value)
                ).pack()

                tk.Radiobutton(
                    item,
                    variable=variable,
                    value=value
                ).pack()

        button_row = tk.Frame(self.body)
        button_row.pack(fill="x", pady=(10, 0))

        tk.Button(
            button_row,
            text="Cancel",
            command=self.destroy,
            width=12
        ).pack(side="right", padx=(6, 0))

        tk.Button(
            button_row,
            text="Save Evaluation",
            command=self.save_feedback,
            width=16,
            bg="#2196F3",
            fg="white"
        ).pack(side="right")

    def save_feedback(self):
        import json
        from datetime import datetime, timezone

        if not self.user_name.get().strip():
            messagebox.showwarning(
                "Validation",
                "User Name is required.",
                parent=self
            )
            return

        if not self.company.get().strip():
            messagebox.showwarning(
                "Validation",
                "Company is required.",
                parent=self
            )
            return

        evaluation_dir = (
            self.master.jobs.base_dir.resolve().parent /
            "evaluations"
        )

        evaluation_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        timestamp = datetime.now(timezone.utc)

        data = {
            "timestamp_utc": timestamp.isoformat(),
            "user_name": self.user_name.get().strip(),
            "company": self.company.get().strip(),
            "department": self.department.get().strip(),
            "most_useful_feature": self.most_useful_feature.get("1.0", "end").strip(),
            "biggest_issue": self.biggest_issue.get("1.0", "end").strip(),
            "requested_enhancements": self.requested_enhancements.get("1.0", "end").strip(),
            "additional_comments": self.additional_comments.get("1.0", "end").strip(),
            "ratings": {
                "pid_processing": self.pid_processing.get(),
                "scope_analysis": self.scope_analysis.get(),
                "bom_generation": self.bom_generation.get(),
                "drawing_review": self.drawing_review.get(),
                "overall_experience": self.overall_experience.get(),
            }
        }

        path = (
            evaluation_dir /
            f"evaluation-{timestamp.strftime('%Y%m%d-%H%M%S')}.json"
        )

        with path.open("w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
            file.write("\n")

        messagebox.showinfo(
            "Evaluation Saved",
            f"Saved:\n{path}",
            parent=self
        )

        self.destroy()
class NewJobWindow(tk.Toplevel):
    def __init__(self, parent, job_number: str = "", files: dict | None = None):
        super().__init__(parent)
        self.parent = parent
        self.title("New Job")
        self.geometry("450x400")
        self.scroller = ScrollFrame(self, padx=20, pady=20)
        self.scroller.pack(fill="both", expand=True)
        self.body = self.scroller.body
        self.files: dict[str, str] = dict(files or {})

        tk.Label(self.body, text="Job Number:").pack(anchor="w")
        self.job_number_entry = tk.Entry(self.body, width=40)
        self.job_number_entry.pack(pady=5)
        self.job_number_entry.insert(0, job_number)
        self.job_number_entry.focus_set()

        self.pid_label = self._drop_area("P&ID File", "pid")
        self.scope_label = self._drop_area("Scope File (optional)", "scope")

        tk.Button(self.body, text="Create Job", command=self.submit, width=20,
                  bg="#4CAF50", fg="white").pack(pady=10)

    def _drop_area(self, title: str, key: str) -> tk.Label:
        tk.Label(self.body, text=f"{title}:").pack(anchor="w", pady=(10, 0))
        current = self.files.get(key)
        area = tk.Label(self.body, text=current or f"Drag & drop {title} here", relief="groove",
                        bd=2, height=4, bg="#f0f0f0", wraplength=380)
        area.pack(fill="x", pady=5)
        area.drop_target_register(DND_FILES)
        area.dnd_bind("<<Drop>>", lambda event, k=key, a=area: self._on_drop(event, k, a))
        return area

    def _on_drop(self, event, key: str, area: tk.Label):
        paths = parse_dropped_files(self, event.data)
        if paths:
            self.files[key] = paths[0]
            area.config(text=paths[0])

    def submit(self):
        job_number = self.job_number_entry.get().strip()
        if not job_number:
            # No job number: return to a fresh Create Job screen (dropped files are kept).
            messagebox.showerror("Job number required", "Please enter a job number.")
            files = dict(self.files)
            parent = self.parent
            self.destroy()
            parent.open_new_job_window(files=files)
            return
        if "pid" not in self.files:
            messagebox.showerror("Error", "Provide the P&ID file.")
            return
        try:
            data = self.parent.jobs.add_job_files(
                job_number, self.files["pid"], self.files.get("scope")
            )
        except (OSError, ValueError) as exc:
            messagebox.showerror("Error", f"Could not create job: {exc}")
            return
        messagebox.showinfo(
            "Job Created",
            f"Job {job_number} created.\n\nJob file: {data.get('job_file')}\n"
            f"P&ID: {data.get('pid_file')}\nScope: {data.get('scope_file') or 'none (taken from the P&ID)'}\n\n"
            "Click the job on the dashboard to generate its BOM.",
        )
        self.parent.show_dashboard()
        self.destroy()


def main():
    JobManagerApp().mainloop()


if __name__ == "__main__":
    main()
