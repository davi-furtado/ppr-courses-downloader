from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import TimeoutException

from bs4 import BeautifulSoup
from markdownify import markdownify
import re
from datetime import datetime

import time
import threading
import hashlib
import unicodedata
import json
import os
import shutil
from collections.abc import Callable
from typing import Literal
from urllib.parse import quote, urljoin, urlparse

import questionary

LOGIN_URL = "https://padrepauloricardo.org/entrar"
COURSES_URL = "https://padrepauloricardo.org/cursos"
PROFILE_URL_PART = "quem-esta-assistindo"

# Written inside a course folder when all of its classes were processed
COMPLETE_MARKER = ".complete"

# Subfolder of a course where the pdf materials are saved
MATERIALS_DIR = "materiais"
# Temporary folder where the pdfs of one class are downloaded before being moved
STAGING_DIR = ".downloading"
# Written inside a course folder when the materials of all its classes were processed
MATERIALS_MARKER = ".materials"

# Presentation of a course, saved in its folder
COURSE_INTRO_FILENAME = "0. Apresentação do curso.md"
# Names used by previous versions, removed when the index is written
LEGACY_COURSE_INTRO_FILENAMES = (
    "0. Apresentação_do_curso.md",
    "Apresentação_do_curso.md",
)

CourseStatus = Literal["new", "partial", "complete"]
ExistingPolicy = Literal["resume", "replace_all", "ask"]


class DownloadStopped(Exception):
    """The user asked to stop (or cancelled the login)."""


class CourseScraper:
    def __init__(
        self,
        base_download_dir: str | None = None,
        cookies_file: str = "cookies.json",
        on_log: Callable[[str], None] | None = None,
        on_progress: Callable[[float, str], None] | None = None,
        credentials_provider: Callable[[], tuple[str, str] | None] | None = None,
        stop_event: threading.Event | None = None,
        keep_browser_open: bool = True,
        debug_mode: bool = True,
    ) -> None:
        """
        base_download_dir: folder of the courses (default: ./downloads).
        on_log / on_progress / credentials_provider / stop_event let a graphical
        interface follow, answer and stop the work; without them the scraper
        prints and asks in the terminal.
        """
        self.on_log = on_log
        self.on_progress = on_progress
        self.credentials_provider = credentials_provider
        self.stop_event = stop_event
        # (index of the current item, number of items) used to report progress
        self.progress_slot: tuple[int, int] = (0, 1)
        self.MAX_WAIT_TIME: int = 10
        self.MIN_WAIT_TIME: int = 3
        self.DEBUG_MODE: bool = debug_mode
        self.email: str = ""
        self.password: str = ""

        self.base_download_dir: str = os.path.abspath(base_download_dir or "downloads")
        self.current_download_dir: str = (
            self.base_download_dir
        )  # Track current download directory
        self.log_file: str = os.path.join(self.base_download_dir, "log.txt")

        # Create downloads directory if it doesn't exist
        os.makedirs(self.base_download_dir, exist_ok=True)

        # Initialize log file
        self._init_log_file()

        chrome_options = Options()
        chrome_options.add_experimental_option(
            "prefs",
            {
                "download.default_directory": self.base_download_dir,
                "download.prompt_for_download": False,
                "download.directory_upgrade": True,
                "safebrowsing.enabled": True,
            },
        )
        # Keep the browser open (on the courses page) when the script finishes
        chrome_options.add_experimental_option("detach", keep_browser_open)

        self.driver: webdriver.Chrome = webdriver.Chrome(options=chrome_options)
        self.cookies_file: str = cookies_file
        # materials folder -> hashes of the pdfs it already holds
        self._material_hashes: dict[str, set[str]] = {}

        self.log("=" * 40)
        self.log("System started")
        self.log("=" * 40)

    def _init_log_file(self) -> None:
        """Initialize log file with session header"""
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(f"\n\n{'='*40}\n")
            f.write(f"NEW SESSION - {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n")
            f.write(f"{'='*40}\n\n")

    def log(
        self,
        message: str,
        exception: Exception | None = None,
        level: str = "INFO",
    ) -> None:
        """
        Log messages with timestamp

        Args:
            message: Message to log
            exception: Exception object (optional)
            level: Log level (INFO, WARNING, ERROR, SUCCESS)
        """
        timestamp = datetime.now().strftime("%H:%M:%S")

        # Define prefix based on level
        prefix_map = {"INFO": "->", "WARNING": "! ", "ERROR": "X ", "SUCCESS": "✓ "}
        prefix = prefix_map.get(level, "->")

        # Format message
        if exception:
            log_message = (
                f"[{timestamp}] {prefix} {message} | Exception: {str(exception)}"
            )
        else:
            log_message = f"[{timestamp}] {prefix} {message}"

        # Display in console if DEBUG_MODE is active
        if self.DEBUG_MODE:
            print(log_message)

        if self.on_log:
            self.on_log(log_message)

        # Save to file
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(log_message + "\n")
        except Exception as e:
            print(f"Error saving log: {e}")

    def ask_credentials(self) -> None:
        """Ask for email and password (in the interface, or in the terminal)."""
        if self.credentials_provider:
            credentials = self.credentials_provider()
            if not credentials or not all(credentials):
                raise DownloadStopped("Login cancelado.")
            self.email, self.password = credentials
            return
        email: str | None = questionary.text("Email:").ask()
        password: str | None = questionary.password("Senha:").ask()
        if not email or not password:  # None means the prompt was cancelled
            raise SystemExit("Login cancelado.")
        self.email = email
        self.password = password

    def check_stop(self) -> None:
        """Raise DownloadStopped if the user asked to stop."""
        if self.stop_event and self.stop_event.is_set():
            raise DownloadStopped("Stopped by the user")

    def report_progress(self, done: int, total: int, message: str) -> None:
        """Overall progress (0 to 1) from the current item and the work in it."""
        if not self.on_progress:
            return
        index, count = self.progress_slot
        overall = (index + done / max(total, 1)) / max(count, 1)
        self.on_progress(min(overall, 1.0), message)

    def close(self) -> None:
        """Close the browser."""
        try:
            self.driver.quit()
        except Exception:
            pass

    def save_cookies(self) -> None:
        """Store cookies to JSON file"""
        with open(self.cookies_file, "w", encoding="utf-8") as file:
            json.dump(self.driver.get_cookies(), file)
        self.log("Cookies saved successfully", level="SUCCESS")

    def load_cookies(self) -> bool:
        """Load cookies from file and add them to driver"""
        if not os.path.exists(self.cookies_file):
            self.log("Cookies file not found", level="WARNING")
            return False

        with open(self.cookies_file, "r") as file:
            cookies = json.load(file)

        for cookie in cookies:
            self.driver.add_cookie(cookie)

        self.log("Cookies loaded successfully", level="SUCCESS")
        return True

    def select_first_profile(self) -> None:
        """Se o site mostrar a tela de perfis, clica sempre no primeiro."""
        if PROFILE_URL_PART not in self.driver.current_url:
            return
        self.log("Profile selection screen detected. Choosing first profile")
        first_profile = WebDriverWait(self.driver, 10).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, "button.profile-gate__tile"))
        )
        first_profile.click()
        WebDriverWait(self.driver, 10).until(
            lambda d: PROFILE_URL_PART not in d.current_url
        )
        self.log("Profile selected", level="SUCCESS")

    def is_logged_in(self) -> bool:
        url = self.driver.current_url.lower()
        return "entrar" not in url and PROFILE_URL_PART not in url

    def login(self, login_url: str) -> None:
        """Perform login using cookies or manual credentials"""
        self.log(f"Starting login process at: {login_url}")

        self.driver.get(login_url)
        self.driver.maximize_window()

        # Try login using cookies (if valid)
        if self.load_cookies():
            self.driver.get(login_url)
            time.sleep(3)
            self.select_first_profile()
            if self.is_logged_in():
                self.save_cookies()  # guarda também o perfil escolhido
                self.log("Logged in using saved cookies", level="SUCCESS")
                return
            else:
                self.log("Cookies invalid. Performing manual login", level="WARNING")

        # Manual login
        self.ask_credentials()
        self.log("Filling login credentials")
        email_input = WebDriverWait(self.driver, self.MAX_WAIT_TIME).until(
            EC.presence_of_element_located((By.ID, "inputEmail"))
        )
        email_input.send_keys(self.email)

        password_input = WebDriverWait(self.driver, self.MAX_WAIT_TIME).until(
            EC.presence_of_element_located((By.ID, "inputPassword"))
        )
        password_input.send_keys(self.password + Keys.ENTER)

        time.sleep(5)
        self.select_first_profile()

        if not self.is_logged_in():
            raise RuntimeError("Login failed: still on login/profile page")

        self.save_cookies()
        self.log("Manual login completed successfully", level="SUCCESS")

    def download_class_audio(self) -> bool:
        """Start the audio download of the class. True if the button was clicked."""
        try:
            self.log("Searching for audio button")
            WebDriverWait(self.driver, self.MAX_WAIT_TIME).until(
                EC.presence_of_element_located(
                    (By.XPATH, "//*[contains(text(), 'Áudio d')]")
                )
            )
            audio_button = self.driver.find_element(
                By.XPATH, "//*[contains(text(), 'Áudio d')]"
            )
            audio_button.click()
            self.log("Audio download started", level="SUCCESS")
            return True
        except Exception as e:
            self.log("Could not find audio button", e, level="ERROR")
            return False

    def set_download_dir(self, path: str) -> None:
        """Change the folder where Chrome saves new downloads."""
        self.driver.execute_cdp_cmd(
            "Page.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": path},
        )

    @staticmethod
    def wait_for_downloads(folder: str, expected: int = 0, timeout: int = 60) -> bool:
        """
        Wait until the folder has at least `expected` finished files and no
        unfinished (.crdownload) one. Counting files matters because Chrome may
        not have created the .crdownload yet right after the click.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            names = os.listdir(folder)
            partial = any(n.endswith(".crdownload") for n in names)
            if not partial and len(names) >= expected:
                return True
            time.sleep(0.5)
        return False

    @staticmethod
    def file_sha256(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def known_material_hashes(self, materials_dir: str) -> set[str]:
        """Hashes of the pdfs already in the folder (computed once per run)."""
        if materials_dir not in self._material_hashes:
            self._material_hashes[materials_dir] = {
                self.file_sha256(os.path.join(materials_dir, name))
                for name in os.listdir(materials_dir)
                if os.path.isfile(os.path.join(materials_dir, name))
            }
        return self._material_hashes[materials_dir]

    @staticmethod
    def unique_path(folder: str, name: str) -> str:
        """folder/name, or folder/name (2) etc. when that name is already taken."""
        stem, ext = os.path.splitext(name)
        path = os.path.join(folder, name)
        counter = 2
        while os.path.exists(path):
            path = os.path.join(folder, f"{stem} ({counter}){ext}")
            counter += 1
        return path

    def class_number_prefix(self, class_name: str) -> str:
        """Class number as written in the class text file name ("34.")."""
        return self.class_text_filename(class_name).split(" ", 1)[0]

    def store_materials(
        self, staging_dir: str, materials_dir: str, prefix: str = ""
    ) -> None:
        """
        Move downloaded pdfs into the materials folder, named "N. <name>" with
        N the class number. A pdf whose content is already there is dropped; a
        different pdf with an existing name is kept under a new name instead of
        overwriting the old one.
        """
        known = self.known_material_hashes(materials_dir)
        removed = 0
        for name in sorted(os.listdir(staging_dir)):
            path = os.path.join(staging_dir, name)
            if name.endswith(".crdownload") or not os.path.isfile(path):
                continue
            digest = self.file_sha256(path)
            if digest in known:
                os.remove(path)
                removed += 1
                continue
            stem, ext = os.path.splitext(name)
            stem = re.sub(r"\.(docx?|pptx?|xlsx?)$", "", stem, flags=re.I)
            final_name = self.clean_name(stem) + ext
            if prefix:
                final_name = f"{prefix} {final_name}"
            shutil.move(path, self.unique_path(materials_dir, final_name))
            known.add(digest)
        if removed:
            self.log(f"Skipped {removed} pdf(s) already downloaded")

    def download_class_downloadables(self, class_name: str = "") -> None:
        """
        Download the PDF materials of a class into <course>/materiais.

        Materials are offered per class and the same PDF is often attached to
        several classes, so files with content already present are skipped.
        Each class downloads into a temporary folder first so that same-named
        files never overwrite each other.
        """
        course_dir = self.current_download_dir
        staging_dir = os.path.join(course_dir, STAGING_DIR)
        try:
            self.log("Searching for download links")

            # A class without materials has no 'download-content' list at all
            try:
                section = WebDriverWait(self.driver, self.MIN_WAIT_TIME).until(
                    EC.presence_of_element_located((By.ID, "download-content"))
                )
            except TimeoutException:
                self.log("No downloadable materials in this class")
                return

            pdf_links = [
                link
                for link in section.find_elements(By.TAG_NAME, "a")
                if "(pdf)" in (link.get_attribute("textContent") or "")
            ]
            if not pdf_links:
                self.log("No pdf materials in this class")
                return
            expected = len({link.get_attribute("href") for link in pdf_links})

            # The audio download (started earlier) must finish first: Chrome
            # could otherwise save it in the temporary folder
            self.wait_for_downloads(course_dir, timeout=120)

            materials_dir = os.path.join(course_dir, MATERIALS_DIR)
            os.makedirs(materials_dir, exist_ok=True)
            shutil.rmtree(staging_dir, ignore_errors=True)
            os.makedirs(staging_dir)

            self.set_download_dir(staging_dir)
            try:
                for pdf in pdf_links:
                    title = (pdf.get_attribute("textContent") or "").strip()
                    # JS click: the link may be outside the visible area
                    self.driver.execute_script("arguments[0].click();", pdf)
                    self.log(f"Pdf download started: {title}", level="SUCCESS")
                    time.sleep(0.5)

                if not self.wait_for_downloads(staging_dir, expected):
                    self.log("Pdf downloads did not finish in time", level="WARNING")
            finally:
                self.set_download_dir(course_dir)

            prefix = self.class_number_prefix(class_name) if class_name else ""
            self.store_materials(staging_dir, materials_dir, prefix)

        except Exception as e:
            self.log("Could not download pdf materials", e, level="ERROR")
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def sanitize_filename(self, filename: str) -> str:
        """Remove invalid characters from filename"""
        filename = re.sub(r'[<>:"/\\|?*]', "", filename)
        filename = filename.strip()
        return filename[:200]  # Limit filename length

    def clean_name(self, name: str) -> str:
        """Name without hyphens and underscores: they become single spaces."""
        name = self.sanitize_filename(name)
        return " ".join(name.replace("-", " ").replace("_", " ").split())

    def standard_name(self, class_name: str) -> str:
        """
        File name (without extension) of a class: "N. Title", where N has no
        leading zeros and the title has neither hyphens nor underscores. A class
        without number gets 0.
        """
        text = self.clean_name(class_name)
        # "1.5 Foo" is a title, not the number 1
        match = re.match(r"^(\d+)\.(?!\d)\s*(.*)$", text)
        if match:
            name = f"{int(match.group(1))}. {match.group(2)}".rstrip()
            if not match.group(2):
                name += " Sem título"
        else:
            name = f"0. {text}".rstrip() if text else "0. Sem título"
        # The course index has its own file
        if name + ".md" == COURSE_INTRO_FILENAME:
            name += " (aula)"
        return name

    def class_text_filename(self, class_name: str) -> str:
        """Name of the .md file saved for a class ("34. O valor da sinceridade.md")."""
        return self.standard_name(class_name) + ".md"

    def class_audio_filename(self, class_name: str) -> str:
        """Name of the audio of a class: the same as its text, with .mp3."""
        return self.standard_name(class_name) + ".mp3"

    @staticmethod
    def natural_key(name: str) -> list:
        """Sort key that puts "2." before "10."."""
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]

    @staticmethod
    def html_to_markdown(element, base_url: str) -> str:
        """
        Convert the html of a class text to markdown, keeping the formatting of
        the site (bold, italic, quotes, lists, links...). Relative links become
        absolute so they keep working outside the site.
        """
        for tag in element(["script", "style"]):
            tag.decompose()
        for link in element.find_all("a", href=True):
            link["href"] = urljoin(base_url, link["href"])
        text = markdownify(str(element), heading_style="ATX", bullets="-")
        text = text.replace("\xa0", " ")
        # Blank lines may carry trailing spaces; never keep more than one empty line
        text = re.sub(r"[ \t]+\n", "\n", text)
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    def download_class_summary(self, class_num: int, class_name: str) -> bool:
        """Save the text of the class as a markdown file. True if it was saved."""
        try:
            self.log("Starting class text extraction")

            # Wait for lesson-content__text div to load
            WebDriverWait(self.driver, self.MAX_WAIT_TIME).until(
                EC.presence_of_element_located((By.CLASS_NAME, "lesson-content__text"))
            )

            # The article is filled in after the container shows up
            try:
                WebDriverWait(self.driver, self.MIN_WAIT_TIME).until(
                    lambda d: d.execute_script(
                        "var a = document.querySelector('.lesson-content__text article.editor');"
                        " return !!a && a.textContent.trim().length > 0;"
                    )
                )
            except TimeoutException:
                self.log("Class article is empty or did not load", level="WARNING")

            self.log("Class content loaded, processing HTML")

            soup = BeautifulSoup(self.driver.page_source, "html.parser")
            lesson_content = soup.find("div", class_="lesson-content__text")
            if not lesson_content:
                self.log("Could not find lesson-content__text div", level="ERROR")
                return False

            title_element = lesson_content.find("h2", class_="lesson-text__title")
            title = (
                title_element.get_text(strip=True)
                if title_element
                else class_name or "untitled_lesson"
            )
            self.log(f"Extracted title: {title}")

            theme_element = lesson_content.find("span", class_="lesson-text__theme")
            course = theme_element.get_text(strip=True) if theme_element else ""

            description_element = lesson_content.find(
                "div", class_="lesson-text__description"
            )
            description = (
                self.html_to_markdown(description_element, self.driver.current_url)
                if description_element
                else ""
            )

            article = lesson_content.find("article", class_="editor")
            if not article:
                self.log("Could not find article content", level="ERROR")
                return False
            content = self.html_to_markdown(article, self.driver.current_url)
            if not content and not description:
                self.log("Class text is empty, not saved", level="WARNING")
                return False

            # Class number as shown by the site ("34."), the position otherwise
            number_match = re.match(r"\s*(\d+)\.(?!\d)", class_name)
            number = int(number_match.group(1)) if number_match else class_num

            front_matter = "\n".join(
                [
                    "---",
                    f"titulo: {json.dumps(title, ensure_ascii=False)}",
                    f"curso: {json.dumps(course, ensure_ascii=False)}",
                    f"aula: {number}",
                    f"url: {json.dumps(self.driver.current_url)}",
                    "---",
                ]
            )
            parts = [front_matter, f"# {title}"]
            if course:
                parts.append(f"**Curso:** {course}")
            if description:
                parts.append(description)
            if content:
                parts.append("---")
                parts.append(content)
            full_text = "\n\n".join(parts) + "\n"

            self.log(f"Text converted: {len(content)} characters of markdown")

            filename = self.class_text_filename(class_name)
            filepath = os.path.join(self.current_download_dir, filename)
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(full_text)

            self.log(f"Text saved successfully to: {filename}", level="SUCCESS")
            return True

        except Exception as e:
            self.log("Error downloading class summary", e, level="ERROR")
            return False

    def rename_new_audio(
        self, course_dir: str, before: set[str], class_name: str
    ) -> None:
        """
        Chrome saves the audio with the name sent by the server (with broken
        accents and numbering). Rename the one downloaded for this class to the
        name of its text. `before` is the content of the folder before the
        download started. Call it only when the audio download was started.
        """

        def new_audios() -> list[str]:
            return [
                n
                for n in os.listdir(course_dir)
                if n.endswith(".mp3") and n not in before
            ]

        # Wait for the file to show up and for the download to finish
        deadline = time.time() + 180
        while time.time() < deadline:
            partial = any(n.endswith(".crdownload") for n in os.listdir(course_dir))
            if new_audios() and not partial:
                break
            time.sleep(0.5)

        found = new_audios()
        if len(found) != 1:
            self.log(
                f"{len(found)} new audio file(s) for class '{class_name}', not renamed",
                level="WARNING",
            )
            return

        source = os.path.join(course_dir, found[0])
        target = os.path.join(course_dir, self.class_audio_filename(class_name))
        for attempt in range(2):
            try:
                if os.path.exists(target):
                    # Already downloaded in a previous run
                    os.remove(source)
                    self.log(f"Audio already exists, duplicate removed: {found[0]}")
                else:
                    os.rename(source, target)
                    self.log(f"Audio renamed: {os.path.basename(target)}")
                return
            except OSError as e:
                if attempt == 0:
                    time.sleep(1)  # e.g. antivirus still scanning the file
                else:
                    self.log(f"Could not rename audio {found[0]}", e, level="WARNING")

    def parse_course_page(self) -> dict:
        """
        Read the course page that is open in the browser: title, link,
        presentation text and the sections with their classes.
        """
        url = self.driver.current_url
        soup = BeautifulSoup(self.driver.page_source, "html.parser")

        title_element = soup.select_one(".banner__title")
        summary_element = soup.select_one("p.banner__description")
        content_element = soup.select_one(".course-description-content")

        def read_lesson(link) -> dict:
            name_element = link.select_one(".class__title")
            duration_element = link.select_one(".class__duration")
            return {
                "name": (
                    " ".join(name_element.get_text(" ").split()) if name_element else ""
                ),
                "url": urljoin(url, link.get("href", "")),
                "duration": (
                    duration_element.get_text(strip=True) if duration_element else ""
                ),
            }

        # The classes of a section are inside its "category" block; courses
        # without sections have the classes directly in the list
        sections: list[dict] = []
        container = soup.select_one("#classes")
        for element in container.find_all(True, recursive=False) if container else []:
            element_classes = element.get("class", [])
            if "category" in element_classes:
                section_title = element.select_one(".category__title")
                section_duration = element.select_one(".category__duration")
                sections.append(
                    {
                        "title": (
                            section_title.get_text(strip=True) if section_title else ""
                        ),
                        "duration": (
                            section_duration.get_text(strip=True)
                            if section_duration
                            else ""
                        ),
                        "lessons": [
                            read_lesson(link)
                            for link in element.find_all("a", class_="class")
                        ],
                    }
                )
            elif element.name == "a" and "class" in element_classes:
                if not sections or sections[-1]["title"]:
                    sections.append({"title": "", "duration": "", "lessons": []})
                sections[-1]["lessons"].append(read_lesson(element))

        return {
            "url": url,
            "course": title_element.get_text(strip=True) if title_element else "",
            "summary": (
                self.html_to_markdown(summary_element, url) if summary_element else ""
            ),
            "content": (
                self.html_to_markdown(content_element, url) if content_element else ""
            ),
            "sections": sections,
        }

    def write_course_index(self, course_dir: str, info: dict) -> bool:
        """
        Write COURSE_INTRO_FILENAME in the course folder: link, presentation,
        table of contents (sections and classes) and the files of the course.
        The "0" in the name makes it the first file of the folder.
        """
        try:
            for legacy_name in LEGACY_COURSE_INTRO_FILENAMES:
                legacy = os.path.join(course_dir, legacy_name)
                if os.path.exists(legacy):
                    os.remove(legacy)

            names = sorted(os.listdir(course_dir), key=self.natural_key)
            texts = [
                n for n in names if n.endswith(".md") and n != COURSE_INTRO_FILENAME
            ]
            audios = [n for n in names if n.endswith(".mp3")]
            materials_dir = os.path.join(course_dir, MATERIALS_DIR)
            materials = (
                sorted(
                    (
                        n
                        for n in os.listdir(materials_dir)
                        if os.path.isfile(os.path.join(materials_dir, n))
                    ),
                    key=self.natural_key,
                )
                if os.path.isdir(materials_dir)
                else []
            )

            def link(label: str, path: str) -> str:
                label = label.replace("[", "(").replace("]", ")")
                return f"[{label}]({quote(path)})"

            # The audio of a class has the same name as its text
            audio_by_stem = {os.path.splitext(a)[0]: a for a in audios}

            url = info["url"]
            course = info["course"]
            parts = [
                "\n".join(
                    [
                        "---",
                        f"titulo: {json.dumps('Apresentação do curso', ensure_ascii=False)}",
                        f"curso: {json.dumps(course, ensure_ascii=False)}",
                        f"url: {json.dumps(url)}",
                        "---",
                    ]
                ),
                "# Apresentação do curso",
            ]
            if course:
                parts.append(f"**Curso:** {course}")
            parts.append(f"**Link do curso:** <{url}>")
            if info["summary"]:
                parts.append(info["summary"])
            if info["content"]:
                parts.append("---")
                parts.append(info["content"])

            if info["sections"]:
                parts.append("## Sumário")
            for section in info["sections"]:
                if section["title"]:
                    heading = f"### {section['title']}"
                    if section["duration"]:
                        heading += f" ({section['duration']})"
                    parts.append(heading)
                lines = []
                for lesson in section["lessons"]:
                    text_name = self.class_text_filename(lesson["name"])
                    entry = (
                        link(lesson["name"], text_name)
                        if text_name in texts
                        else lesson["name"]
                    )
                    if lesson["duration"]:
                        entry += f" · {lesson['duration']}"
                    audio = audio_by_stem.get(os.path.splitext(text_name)[0])
                    if audio:
                        entry += f" · {link('áudio', audio)}"
                    lines.append(f"- {entry}")
                parts.append("\n".join(lines))

            parts.append("## Arquivos do curso")
            for heading, files, prefix in (
                (f"Textos ({len(texts)})", texts, ""),
                (f"Áudios ({len(audios)})", audios, ""),
                (f"Materiais ({len(materials)})", materials, MATERIALS_DIR + "/"),
            ):
                if files:
                    parts.append(f"### {heading}")
                    parts.append("\n".join(f"- {link(n, prefix + n)}" for n in files))

            with open(
                os.path.join(course_dir, COURSE_INTRO_FILENAME), "w", encoding="utf-8"
            ) as f:
                f.write("\n\n".join(parts) + "\n")
            self.log("Course presentation and index saved", level="SUCCESS")
            return True
        except Exception as e:
            self.log("Could not save the course presentation", e, level="ERROR")
            return False

    def get_class_material(
        self,
        class_info: tuple[str, str],
        class_num: int,
        first_time: bool = False,
    ) -> bool:
        """Navigate to class URL and download materials"""
        class_name = class_info[0]
        class_url = class_info[1]

        self.log(f"Accessing class {class_num} URL: {class_url}")
        self.driver.get(class_url)

        if first_time:
            try:
                review_button = WebDriverWait(self.driver, self.MIN_WAIT_TIME).until(
                    EC.element_to_be_clickable(
                        (By.CSS_SELECTOR, ".course-review__ask-later")
                    )
                )
                review_button.click()
                self.log("Review popup closed")
            except:
                pass

        # Let a download of the previous class finish before taking the snapshot
        self.wait_for_downloads(self.current_download_dir, timeout=120)
        files_before = set(os.listdir(self.current_download_dir))
        audio_started = self.download_class_audio()
        text_saved = self.download_class_summary(class_num, class_name)
        self.download_class_downloadables(class_name)
        if audio_started:
            self.rename_new_audio(self.current_download_dir, files_before, class_name)
        return text_saved

    def get_all_classes_links(self, course_url: str) -> list[tuple[str, str]]:
        """Get all class URLs from a course"""
        self.log(f"Getting class list from course: {course_url}")
        self.driver.get(course_url)

        # Wait until lessons load
        WebDriverWait(self.driver, self.MAX_WAIT_TIME).until(
            EC.presence_of_all_elements_located((By.ID, "course-classes"))
        )
        all_classes = self.driver.find_elements(By.CSS_SELECTOR, "a.class")

        classes_list: list[tuple[str, str]] = []
        for class_info in all_classes:
            href = class_info.get_attribute("href")
            if not href:
                self.log("Skipping class without link", level="WARNING")
                continue
            name = class_info.find_element(
                By.CSS_SELECTOR, ".class__title"
            ).text.strip()

            classes_list.append((name, href))

        self.log(f"Found {len(classes_list)} classes in course", level="SUCCESS")
        return classes_list

    @staticmethod
    def course_name_from_url(course_url: str) -> str:
        """Last segment of the course URL path (used as the folder name)."""
        name = urlparse(course_url).path.rstrip("/").split("/")[-1]
        if name in ("", ".", ".."):
            raise ValueError(f"Could not get the course name from: {course_url}")
        return name

    def course_dir_for(self, course_name: str) -> str:
        return os.path.join(self.base_download_dir, course_name)

    def get_course_status(self, course_name: str) -> CourseStatus:
        """
        new      -> no folder (or an empty one)
        partial  -> folder with files but no completion marker
        complete -> folder with the completion marker
        """
        course_dir = self.course_dir_for(course_name)
        if not os.path.isdir(course_dir) or not os.listdir(course_dir):
            return "new"
        if os.path.exists(os.path.join(course_dir, COMPLETE_MARKER)):
            return "complete"
        return "partial"

    def confirm_replace_course(self, course_name: str, status: CourseStatus) -> bool:
        """Ask whether an already existing course should be replaced."""
        if status == "complete":
            message = f'O curso "{course_name}" já foi baixado. Deseja substituí-lo?'
        else:
            message = (
                f'O curso "{course_name}" foi baixado parcialmente. '
                "Deseja baixá-lo novamente (substituindo a pasta)?"
            )
        return bool(questionary.confirm(message, default=False).unsafe_ask())

    def ask_existing_policy(self, existing_count: int) -> ExistingPolicy:
        """Ask what to do with courses that already exist in the downloads folder."""
        answer: ExistingPolicy = questionary.select(
            f"{existing_count} curso(s) já existem na pasta de downloads. "
            "O que deseja fazer?",
            choices=[
                questionary.Choice(
                    "Terminar de baixar (cursos que faltam e aulas ausentes nos existentes)",
                    value="resume",
                ),
                questionary.Choice(
                    "Baixar tudo e substituir os existentes", value="replace_all"
                ),
                questionary.Choice(
                    "Perguntar individualmente para cada curso existente",
                    value="ask",
                ),
            ],
        ).unsafe_ask()
        return answer

    def should_skip_existing(
        self, policy: ExistingPolicy, course_name: str, status: CourseStatus
    ) -> bool:
        """Decide whether an already existing course is skipped."""
        if policy == "ask":
            return not self.confirm_replace_course(course_name, status)
        return False  # resume and replace_all never skip

    def _download_course(self, course_url: str, resume: bool = False) -> None:
        """
        Download a course.

        resume=False: an existing folder is deleted and the course is downloaded
        from scratch.
        resume=True: an existing folder is kept and only the classes whose text
        file is missing are downloaded.
        """
        course_name = self.course_name_from_url(course_url)
        course_dir = self.course_dir_for(course_name)

        if os.path.isdir(course_dir) and not resume:
            self.log(f"Removing existing folder: {course_dir}", level="WARNING")
            shutil.rmtree(course_dir)
        os.makedirs(course_dir, exist_ok=True)

        # The course is only complete again after this run finishes
        marker_path = os.path.join(course_dir, COMPLETE_MARKER)
        if os.path.exists(marker_path):
            os.remove(marker_path)

        # Same for the materials. Remember if a previous run had finished them:
        # if not (older version, interrupted run) the classes that already have
        # their text still need a pass to fetch their pdfs.
        materials_marker = os.path.join(course_dir, MATERIALS_MARKER)
        materials_done = os.path.exists(materials_marker)
        if materials_done:
            os.remove(materials_marker)
        self._material_hashes.pop(os.path.join(course_dir, MATERIALS_DIR), None)

        # Update current download directory for this course
        self.current_download_dir = course_dir

        self.log(f"Starting course download: {course_name}")
        self.log(f"Destination directory: {course_dir}")

        # Change Chrome download folder at runtime
        self.set_download_dir(course_dir)

        classes_info = self.get_all_classes_links(course_url)
        course_info = self.parse_course_page()

        # (position in the course, class info) of the classes still to download
        all_classes = list(enumerate(classes_info, start=1))
        pending = all_classes
        if resume:
            pending = [
                (index, info)
                for index, info in all_classes
                if not os.path.exists(
                    os.path.join(course_dir, self.class_text_filename(info[0]))
                )
            ]
            self.log(
                f"{len(classes_info) - len(pending)} of {len(classes_info)} "
                f"classes already downloaded, {len(pending)} missing"
            )

        text_failures: list[str] = []
        for position, (index, class_info) in enumerate(pending, start=1):
            self.check_stop()
            self.report_progress(
                position - 1,
                len(pending),
                f"{course_name}: class {index}/{len(classes_info)}",
            )
            self.log(f"Processing class {index}/{len(classes_info)}")
            if not self.get_class_material(
                class_info, index, first_time=(position == 1)
            ):
                text_failures.append(class_info[0])
            time.sleep(1)

        if resume and not materials_done:
            pending_indexes = {index for index, _ in pending}
            for index, class_info in all_classes:
                if index in pending_indexes:
                    continue  # already got its materials above
                self.check_stop()
                self.log(f"Fetching materials of class {index}/{len(classes_info)}")
                self.driver.get(class_info[1])
                self.download_class_downloadables(class_info[0])
                time.sleep(1)

        self.write_course_index(course_dir, course_info)

        if text_failures:
            # No completion marker: the course stays "partial" and a resume
            # fetches the missing texts
            self.log(
                f"{len(text_failures)} class text(s) not saved, course left "
                f"incomplete: {', '.join(text_failures)}",
                level="ERROR",
            )
            return

        # Only reached if the loop was not interrupted by an error
        for path in (marker_path, materials_marker):
            with open(path, "w", encoding="utf-8"):
                pass

        self.log(f"Course download completed: {course_name}", level="SUCCESS")

    def download_course(self, course_url: str) -> None:
        """Download a single course, asking before replacing an existing one."""
        course_name = self.course_name_from_url(course_url)
        status = self.get_course_status(course_name)

        if status != "new" and not self.confirm_replace_course(course_name, status):
            self.log(f"Kept existing course: {course_name}", level="WARNING")
            return

        self._download_course(course_url)

    def get_all_courses_links(self, courses_url: str) -> list[str | None]:
        """Get all course URLs from courses page"""
        self.log(f"Getting courses list from: {courses_url}")
        self.driver.get(courses_url)

        # Wait until courses load
        WebDriverWait(self.driver, self.MAX_WAIT_TIME).until(
            EC.presence_of_all_elements_located((By.CLASS_NAME, "course-card"))
        )

        links = self.driver.find_elements(By.CLASS_NAME, "course-card")
        urls: list[str | None] = [link.get_attribute("href") for link in links]
        self.log(f"Found {len(urls)} courses", level="SUCCESS")
        return urls

    def download_all_courses(
        self,
        courses_url: str = COURSES_URL,
        policy: ExistingPolicy | None = None,
        course_urls: list[str] | None = None,
    ) -> None:
        """
        Download all courses from platform (or only course_urls).
        policy: what to do with existing courses; asked in the terminal if None.
        """
        self.log("Starting download of all courses")
        raw_urls: list[str | None] = (
            list(course_urls)
            if course_urls
            else self.get_all_courses_links(courses_url)
        )

        try:
            enable_cookies_button = WebDriverWait(
                self.driver, self.MIN_WAIT_TIME
            ).until(EC.element_to_be_clickable((By.ID, "c-p-bn")))
            enable_cookies_button.click()
            self.log("Cookies banner accepted")
        except:
            pass

        courses: list[tuple[str, str]] = []
        for index, url in enumerate(raw_urls, start=1):
            if not url:
                self.log(f"Skipping empty URL for course {index}", level="WARNING")
                continue
            courses.append((self.course_name_from_url(url), url))

        existing = [
            name for name, _ in courses if self.get_course_status(name) != "new"
        ]
        if policy is None:
            policy = "replace_all"
            if existing:
                policy = self.ask_existing_policy(len(existing))

        for index, (course_name, url) in enumerate(courses, start=1):
            self.check_stop()
            self.progress_slot = (index - 1, len(courses))
            self.report_progress(0, 1, f"Course {index}/{len(courses)}: {course_name}")
            status = self.get_course_status(course_name)
            if status != "new" and self.should_skip_existing(
                policy, course_name, status
            ):
                self.log(
                    f"Course {index}/{len(courses)} skipped: {course_name}",
                    level="WARNING",
                )
                continue

            self.log(f"Course {index}/{len(courses)}: {course_name}")
            # "resume" keeps existing folders and only fetches what is missing
            self._download_course(url, resume=(policy == "resume" and status != "new"))
            time.sleep(1)

        self.log("All courses download completed!", level="SUCCESS")

    def download_texts_only(
        self,
        courses_url: str = COURSES_URL,
        course_urls: list[str] | None = None,
    ) -> None:
        """
        Download only the markdown text of the classes that do not have it yet,
        in every course. Audio, pdfs and the completion markers are not touched,
        so it can be run over a folder that was already downloaded.
        """
        self.log("Starting download of the class texts only")
        urls = [
            u for u in (course_urls or self.get_all_courses_links(courses_url)) if u
        ]

        failed: list[str] = []
        for index, url in enumerate(urls, start=1):
            self.check_stop()
            self.progress_slot = (index - 1, len(urls))
            course_name = self.course_name_from_url(url)
            self.report_progress(0, 1, f"Course {index}/{len(urls)}: {course_name}")
            course_dir = self.course_dir_for(course_name)

            # Courses not fully downloaded must go through the normal download,
            # otherwise their missing audio would be mistaken for done
            if self.get_course_status(course_name) != "complete":
                self.log(
                    f"Course not fully downloaded, skipped: {course_name}",
                    level="WARNING",
                )
                continue
            self.current_download_dir = course_dir

            self.log(f"Course {index}/{len(urls)}: {course_name}")
            try:
                classes = self.get_all_classes_links(url)
                course_info = self.parse_course_page()
                for number, (class_name, class_url) in enumerate(classes, start=1):
                    self.check_stop()
                    self.report_progress(
                        number - 1,
                        len(classes),
                        f"{course_name}: class {number}/{len(classes)}",
                    )
                    filename = self.class_text_filename(class_name)
                    if os.path.exists(os.path.join(course_dir, filename)):
                        continue
                    self.log(f"Class {number}/{len(classes)}: {class_name}")
                    self.driver.get(class_url)
                    if not self.download_class_summary(number, class_name):
                        failed.append(f"{course_name}: {class_name}")
                    time.sleep(1)
                if not self.write_course_index(course_dir, course_info):
                    failed.append(f"{course_name}: course presentation")
            except DownloadStopped:
                raise
            except Exception as e:
                self.log(f"Course failed: {course_name}", e, level="ERROR")
                failed.append(f"{course_name}: course")

        if failed:
            self.log(f"{len(failed)} class text(s) failed:", level="ERROR")
            for item in failed:
                self.log(f"  {item}", level="ERROR")
        self.log("Class texts download completed!", level="SUCCESS")

    def go_to_courses_page(self, courses_url: str = COURSES_URL) -> None:
        """Leave the browser on the courses page."""
        try:
            self.driver.get(courses_url)
            self.log("Browser left on the courses page")
        except Exception as e:
            self.log("Could not go back to the courses page", e, level="WARNING")
