import json
import queue
import sys
import threading
from pathlib import Path
from tkinter import filedialog, messagebox
from urllib.parse import urlsplit

import customtkinter as ctk

from scraper import COURSES_URL, LOGIN_URL, CourseScraper, DownloadStopped


def app_directory() -> Path:
    return (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent
    )


def default_output_directory() -> Path:
    existing = app_directory() / "downloads"
    if existing.is_dir():
        return existing
    return Path.home() / "Downloads" / "PPR Courses Downloader"


def normalize_course_link(link: str) -> str:
    parsed = urlsplit(link.strip())
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def is_course_link(link: str) -> bool:
    parsed = urlsplit(link)
    parts = [part for part in parsed.path.split("/") if part]
    return (
        parsed.netloc in {"padrepauloricardo.org", "www.padrepauloricardo.org"}
        and len(parts) == 2
        and parts[0] == "cursos"
    )


class LoginDialog(ctk.CTkToplevel):
    """Asks for the e-mail and password; the answer goes to `reply`."""

    def __init__(self, parent: ctk.CTk, reply: queue.Queue) -> None:
        super().__init__(parent)
        self.reply = reply
        self.answered = False

        self.title("Sign in")
        self.geometry("360x250")
        self.resizable(False, False)
        self.grid_columnconfigure(0, weight=1)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)

        ctk.CTkLabel(
            self,
            text="Sign in",
            font=ctk.CTkFont(size=20, weight="bold"),
        ).grid(row=0, column=0, padx=24, pady=(20, 4), sticky="w")
        ctk.CTkLabel(
            self,
            text="The password is only used to sign in and is not saved.",
            wraplength=310,
            justify="left",
        ).grid(row=1, column=0, padx=24, pady=(0, 10), sticky="w")

        self.email_entry = ctk.CTkEntry(self, placeholder_text="E-mail")
        self.email_entry.grid(row=2, column=0, padx=24, pady=(0, 8), sticky="ew")
        self.password_entry = ctk.CTkEntry(self, placeholder_text="Password", show="•")
        self.password_entry.grid(row=3, column=0, padx=24, pady=(0, 14), sticky="ew")
        self.password_entry.bind("<Return>", lambda _event: self.submit())

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.grid(row=4, column=0, padx=24, pady=(0, 16), sticky="ew")
        buttons.grid_columnconfigure((0, 1), weight=1)
        ctk.CTkButton(
            buttons,
            text="Cancel",
            fg_color="transparent",
            border_width=1,
            command=self.cancel,
        ).grid(row=0, column=0, padx=(0, 6), sticky="ew")
        ctk.CTkButton(buttons, text="Sign in", command=self.submit).grid(
            row=0, column=1, padx=(6, 0), sticky="ew"
        )

        self.after(150, self.email_entry.focus)
        self.after(150, self.lift)

    def submit(self) -> None:
        email = self.email_entry.get().strip()
        password = self.password_entry.get()
        if not email or not password:
            return
        self.finish((email, password))

    def cancel(self) -> None:
        self.finish(None)

    def finish(self, result: tuple[str, str] | None) -> None:
        if self.answered:
            return
        self.answered = True
        self.reply.put(result)
        self.destroy()


class DownloaderApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("PPR Courses Downloader")
        self.geometry("820x720")
        self.minsize(720, 640)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(8, weight=1)

        self.stop_requested = threading.Event()
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.scraper: CourseScraper | None = None
        self.worker: threading.Thread | None = None

        ctk.CTkLabel(
            self,
            text="PPR Courses Downloader",
            font=ctk.CTkFont(size=24, weight="bold"),
        ).grid(row=0, column=0, padx=24, pady=(20, 12), sticky="w")

        ctk.CTkLabel(
            self,
            text="Course links (one per line; leave empty to download all courses):",
        ).grid(row=1, column=0, padx=24, sticky="w")
        mono_font = ctk.CTkFont(family="Consolas", size=13)
        self.links_box = ctk.CTkTextbox(self, height=120, font=mono_font)
        self.links_box.grid(row=2, column=0, padx=24, pady=(6, 14), sticky="nsew")

        options = ctk.CTkFrame(self)
        options.grid(row=3, column=0, padx=24, pady=(0, 14), sticky="ew")
        options.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(options, text="Download").grid(
            row=0, column=0, padx=12, pady=10, sticky="w"
        )
        self.mode_var = ctk.StringVar(value="Everything")
        ctk.CTkSegmentedButton(
            options,
            values=["Everything", "Texts only"],
            variable=self.mode_var,
        ).grid(row=0, column=1, padx=12, pady=10, sticky="ew")

        ctk.CTkLabel(options, text="Existing courses").grid(
            row=1, column=0, padx=12, pady=(0, 10), sticky="w"
        )
        self.conflict_var = ctk.StringVar(value="Continue and skip")
        ctk.CTkSegmentedButton(
            options,
            values=["Continue and skip", "Replace"],
            variable=self.conflict_var,
        ).grid(row=1, column=1, padx=12, pady=(0, 10), sticky="ew")

        destination = ctk.CTkFrame(self)
        destination.grid(row=4, column=0, padx=24, pady=(0, 14), sticky="ew")
        destination.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(destination, text="Save to").grid(
            row=0, column=0, padx=12, pady=10
        )
        self.output_var = ctk.StringVar(value=self.load_saved_directory())
        ctk.CTkEntry(destination, textvariable=self.output_var).grid(
            row=0, column=1, padx=(0, 8), pady=10, sticky="ew"
        )
        ctk.CTkButton(
            destination, text="Choose", width=90, command=self.choose_directory
        ).grid(row=0, column=2, padx=(0, 12), pady=10)

        actions = ctk.CTkFrame(self)
        actions.grid(row=5, column=0, padx=24, pady=(0, 10), sticky="ew")
        actions.grid_columnconfigure(0, weight=1)

        self.download_button = ctk.CTkButton(
            actions,
            text="Start downloads",
            height=42,
            command=self.start_download,
        )
        self.download_button.grid(row=0, column=0, padx=(12, 6), pady=12, sticky="ew")
        self.stop_button = ctk.CTkButton(
            actions,
            text="Stop",
            height=42,
            width=110,
            fg_color="transparent",
            border_width=1,
            state="disabled",
            command=self.stop_download,
        )
        self.stop_button.grid(row=0, column=1, padx=(6, 12), pady=12)

        self.progress = ctk.CTkProgressBar(self)
        self.progress.grid(row=6, column=0, padx=24, pady=(0, 6), sticky="ew")
        self.progress.set(0)

        self.status = ctk.CTkLabel(self, text="Ready", anchor="w")
        self.status.grid(row=7, column=0, padx=24, pady=(0, 6), sticky="ew")

        self.log_box = ctk.CTkTextbox(self, height=170)
        self.log_box.grid(row=8, column=0, padx=24, pady=(0, 20), sticky="nsew")
        self.log_box.configure(state="disabled")

        self.protocol("WM_DELETE_WINDOW", self.close_app)
        self.poll_events()

    # Settings -----------------------------------------------------------

    def settings_file(self) -> Path:
        return app_directory() / "settings.json"

    def load_saved_directory(self) -> str:
        try:
            data = json.loads(self.settings_file().read_text(encoding="utf-8"))
            saved = str(data.get("output_directory", "")).strip()
            if saved:
                return saved
        except OSError, ValueError:
            pass
        return str(default_output_directory())

    def save_directory(self, directory: Path) -> None:
        try:
            self.settings_file().write_text(
                json.dumps({"output_directory": str(directory)}), encoding="utf-8"
            )
        except OSError:
            pass  # not being able to remember the folder is harmless

    def choose_directory(self) -> None:
        selected = filedialog.askdirectory(initialdir=self.output_var.get())
        if selected:
            self.output_var.set(selected)

    # Log and events -----------------------------------------------------

    def append_log(self, message: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message.rstrip() + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def poll_events(self) -> None:
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "log":
                    self.append_log(str(value))
                elif event == "status":
                    self.status.configure(text=str(value))
                elif event == "progress":
                    self.progress.set(float(value))
                elif event == "login":
                    LoginDialog(self, value)  # type: ignore[arg-type]
                elif event == "done":
                    self.set_busy(False)
        except queue.Empty:
            pass
        self.after(100, self.poll_events)

    def set_busy(self, busy: bool) -> None:
        self.download_button.configure(
            state="disabled" if busy else "normal",
            text="Downloads in progress..." if busy else "Start downloads",
        )
        self.stop_button.configure(state="normal" if busy else "disabled")

    # Actions ------------------------------------------------------------

    def read_links(self) -> list[str] | None:
        """Course links of the text box (unique); None if one is not valid."""
        links: list[str] = []
        invalid: list[str] = []
        for raw_link in self.links_box.get("1.0", "end").splitlines():
            if not raw_link.strip():
                continue
            link = normalize_course_link(raw_link)
            if not link or not is_course_link(link):
                invalid.append(raw_link.strip())
            elif link not in links:
                links.append(link)
        if invalid:
            self.append_log(
                "Not a course link (https://padrepauloricardo.org/cursos/...):"
            )
            for item in invalid:
                self.append_log(f"  {item}")
            return None
        return links

    def start_download(self) -> None:
        links = self.read_links()
        if links is None:
            return

        output_text = self.output_var.get().strip()
        output_dir = (
            Path(output_text).expanduser()
            if output_text
            else default_output_directory()
        )
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.append_log(f"Could not create the output directory: {error}")
            return
        if self.mode_var.get() == "Everything" and self.conflict_var.get() == "Replace":
            target = f"{len(links)} course(s)" if links else "ALL courses"
            if not messagebox.askyesno(
                "Replace existing courses",
                f"Existing folders of {target} will be deleted and downloaded again.\n\nContinue?",
                icon="warning",
                default="no",
            ):
                return
        self.save_directory(output_dir)

        self.stop_requested.clear()
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self.progress.set(0)
        self.status.configure(text="Starting...")
        self.set_busy(True)

        self.worker = threading.Thread(
            target=self.run_downloads,
            args=(
                links,
                output_dir,
                self.mode_var.get() == "Texts only",
                "replace_all" if self.conflict_var.get() == "Replace" else "resume",
            ),
            daemon=True,
        )
        self.worker.start()

    def stop_download(self) -> None:
        self.stop_requested.set()
        self.stop_button.configure(state="disabled")
        self.events.put(("status", "Stopping after the current step..."))

    def request_credentials(self) -> tuple[str, str] | None:
        """Called by the worker: shows the login window and waits for the answer."""
        reply: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self.events.put(("login", reply))
        return reply.get()

    def run_downloads(
        self, links: list[str], output_dir: Path, texts_only: bool, policy: str
    ) -> None:

        def log(message: str) -> None:
            self.events.put(("log", message))

        def progress(fraction: float, message: str) -> None:
            self.events.put(("progress", fraction))
            self.events.put(("status", message))

        try:
            self.events.put(("status", "Opening the browser..."))
            self.scraper = CourseScraper(
                base_download_dir=str(output_dir),
                cookies_file=str(app_directory() / "cookies.json"),
                on_log=log,
                on_progress=progress,
                credentials_provider=self.request_credentials,
                stop_event=self.stop_requested,
                keep_browser_open=False,
                debug_mode=False,
            )
            self.scraper.check_stop()
            self.events.put(("status", "Signing in..."))
            self.scraper.login(LOGIN_URL)

            if texts_only:
                self.scraper.download_texts_only(COURSES_URL, course_urls=links or None)
            else:
                self.scraper.download_all_courses(
                    COURSES_URL, policy=policy, course_urls=links or None
                )

            self.events.put(("progress", 1.0))
            self.events.put(("status", "All downloads completed"))
            self.events.put(("log", "Downloads completed."))
        except DownloadStopped as stopped:
            self.events.put(("status", "Stopped"))
            self.events.put(("log", f"Stopped: {stopped}"))
        except Exception as error:
            self.events.put(("status", "Failed"))
            self.events.put(("log", f"Error: {error}"))
            self.events.put(("log", "Check the errors above and try again."))
        finally:
            if self.scraper:
                self.scraper.close()
                self.scraper = None
            self.events.put(("done", ""))

    def close_app(self) -> None:
        self.stop_requested.set()
        self.finish_close()

    def finish_close(self, attempts: int = 0) -> None:
        scraper = self.scraper
        if scraper:
            scraper.close()
        elif self.worker and self.worker.is_alive() and attempts < 300:
            # the browser is still opening: wait so it can be closed
            self.after(100, lambda: self.finish_close(attempts + 1))
            return
        self.destroy()


if __name__ == "__main__":
    app = DownloaderApp()
    if "--selftest" in sys.argv:
        # Builds the window and closes it: checks that the program starts
        app.after(1200, app.destroy)
    app.mainloop()
