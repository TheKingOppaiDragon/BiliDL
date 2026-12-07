"""BiliDL — Bilibili downloader con sottotitoli inglesi.

GUI: customtkinter. Engine: yt-dlp + Bilibili subtitle API + faster-whisper.
"""
from __future__ import annotations

import os
import queue
import threading
import time
import sys
import json
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from dataclasses import dataclass
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image, ImageTk

from bili_dl import downloader, ffmpeg as ffmpeg_mod, subtitles as subs_mod

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

ACCENT = "#FB7299"  # bilibili pink
BG = "#0f1115"
CARD = "#171a21"
TEXT = "#e8e8e8"
MUTED = "#8a8f98"


@dataclass(frozen=True)
class DownloadJob:
    url: str
    mode: str
    output_dir: str
    subtitles: bool
    embed: bool
    whisper_model: str
    translator: str


class App(ctk.CTk):
    def __init__(self):
        # 1. Chiamiamo il costruttore di CTk ma sovrascriviamo subito l'icona
        super().__init__()
        
        self.title("BiliDL — Bilibili Downloader")
        self.geometry("900x760")
        self.minsize(800, 700)
        self.configure(fg_color=BG)
        self._settings = self._load_settings()

        self.q: queue.Queue = queue.Queue()
        self._busy = False
        self._cancel_event = threading.Event()
        self._installing = False
        self._probe_id = 0
        self._playlist_info = None
        self._playlist_url = ""
        self._dl_start = 0.0
        self._got_pct = False
        self._last_status = ""
        self.output_dir = self._default_output_dir()

        self._build_ui()

        # The Win32 titlebar handle is only final after the window maps, so
        # apply the icon once now and again shortly after (as before).
        self._set_icon()
        self.after(150, self._set_icon)
        self.after(900, self._set_icon)

        self._refresh_ffmpeg_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_queue)
        self.after(200, self._animate_progress)
        self.after(350, self._maybe_show_welcome)

    def _set_icon(self):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        png = os.path.join(base, "assets", "icon.png")
        ico = os.path.join(base, "assets", "BiliDL-high-dpi.ico")
        
        try:
            # --- 1. Icona per Tkinter (se usata) ---
            img = Image.open(png)
            img_small = img.resize((32, 32), Image.LANCZOS)
            self._icon_small = ImageTk.PhotoImage(img_small)
            self.wm_iconphoto(False, self._icon_small)
            
            # --- 2. Icona per Windows (Taskbar e Barra del Titolo) ---
            if os.name == "nt":
                import ctypes
                try:
                    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TheKingOppaiDragon.BiliDL")
                except:
                    pass
                
                hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
                
                # Costanti Windows
                IMAGE_ICON = 1
                LR_LOADFROMFILE = 0x00000010
                WM_SETICON = 0x0080
                ICON_SMALL = 0
                ICON_BIG = 1
                
                # TRUCCO: carichiamo l'icona "piccola" a 32x32 (invece di 16x16)
                # Questo forza Windows a usare una versione più dettagliata anche per la barra del titolo.
                hicon_small = ctypes.windll.user32.LoadImageW(0, ico, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
                
                # L'icona grande (per la taskbar) resta a 256x256
                hicon_big = ctypes.windll.user32.LoadImageW(0, ico, IMAGE_ICON, 256, 256, LR_LOADFROMFILE)
                
                if hicon_small:
                    ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
                if hicon_big:
                    ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
        except Exception:
            pass
    # ------------------------------------------------------------ UI

    def _default_output_dir(self) -> str:
        base = os.path.join(os.path.expanduser("~"), "Videos", "BiliDL")
        os.makedirs(base, exist_ok=True)
        return base

    def _settings_path(self) -> str:
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
        return os.path.join(base, "BiliDL", "settings.json")

    def _load_settings(self) -> dict:
        settings = {
            "show_welcome": True,
            "translator": "google",
            "deepl_key": "",
            "microsoft_key": "",
            "microsoft_region": "",
        }
        try:
            with open(self._settings_path(), "r", encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return settings
        if not isinstance(saved, dict):
            return settings
        if isinstance(saved.get("show_welcome"), bool):
            settings["show_welcome"] = saved["show_welcome"]
        if saved.get("translator") in subs_mod.TRANSLATORS:
            settings["translator"] = saved["translator"]
        for key in ("deepl_key", "microsoft_key", "microsoft_region"):
            if isinstance(saved.get(key), str):
                settings[key] = saved[key].strip()
        return settings

    def _save_settings(self):
        path = self._settings_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self._settings, f, indent=2)
        except OSError as exc:
            messagebox.showwarning("BiliDL Settings", f"Could not save settings: {exc}")

    def _set_translator(self, engine: str):
        if engine not in subs_mod.TRANSLATORS:
            engine = "google"
        self._settings["translator"] = engine
        self._save_settings()
        self.translator_var.set(subs_mod.TRANSLATORS[engine])

    def _on_translator_pick(self, label: str):
        engine = next((k for k, v in subs_mod.TRANSLATORS.items() if v == label), "google")
        self._set_translator(engine)

    def _translation_credentials(self, engine: str):
        if engine == "deepl":
            return self._settings.get("deepl_key") or None, None
        if engine == "microsoft":
            return (self._settings.get("microsoft_key") or None,
                    self._settings.get("microsoft_region") or None)
        return None, None

    def _maybe_show_welcome(self):
        if self._settings.get("show_welcome", True):
            self._show_welcome_tutorial()

    def _show_welcome_tutorial(self):
        existing = getattr(self, "_welcome_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return

        dialog = ctk.CTkToplevel(self)
        self._welcome_window = dialog
        dialog.title("Welcome to BiliDL")
        dialog.geometry("620x640")
        dialog.minsize(560, 580)
        dialog.transient(self)
        dialog.grab_set()
        ctk.CTkLabel(
            dialog, text="Welcome to BiliDL", font=("Segoe UI", 24, "bold"),
            text_color=ACCENT,
        ).pack(anchor="w", padx=28, pady=(24, 4))
        ctk.CTkLabel(
            dialog, text="A quick guide to downloading and playing Bilibili videos.",
            font=("Segoe UI", 12), text_color=MUTED,
        ).pack(anchor="w", padx=28, pady=(0, 16))
        guide = (
            "1. Paste a Bilibili video or playlist URL, then click Check.\n\n"
            "2. Choose Video, Audio, or Playlist and click Download. Playlist downloads save each video separately.\n\n"
            "3. For individual videos, enable English subtitles. BiliDL uses Bilibili's own Chinese subtitle track when one exists; otherwise Whisper transcribes the audio locally. Pick the translator under the subtitle options: Google and MyMemory need no key; DeepL and Microsoft need a free API key entered in Settings.\n\n"
            "4. Use Play in browser to view a checked playlist in the external player without downloading it. Bilibili access restrictions still apply.\n\n"
            "5. Stop cancels the active download or merge. Completed files are kept; an unfinished partial file may remain.\n\n"
            "6. Open output folder shows saved files. Playlist downloads also create an M3U8 playlist for VLC.\n\n"
            "If FFmpeg is missing, use Download FFmpeg for separate audio/video merging and MP3 extraction."
        )
        ctk.CTkLabel(
            dialog, text=guide, font=("Segoe UI", 12), text_color=TEXT,
            anchor="nw", justify="left", wraplength=535,
        ).pack(fill="both", expand=True, padx=28, pady=(0, 18))
        dont_show = tk.BooleanVar(value=not self._settings.get("show_welcome", True))
        ctk.CTkCheckBox(
            dialog, text="Don't show this again", variable=dont_show,
            font=("Segoe UI", 11), text_color=TEXT, fg_color=ACCENT,
            hover_color="#ff8fb3",
        ).pack(anchor="w", padx=28, pady=(0, 14))

        def close():
            self._settings["show_welcome"] = not dont_show.get()
            self._save_settings()
            self._welcome_window = None
            dialog.destroy()

        ctk.CTkButton(
            dialog, text="Get started", width=130, height=36,
            fg_color=ACCENT, hover_color="#ff8fb3", command=close,
        ).pack(anchor="e", padx=28, pady=(0, 22))
        dialog.protocol("WM_DELETE_WINDOW", close)

    def _open_settings(self):
        existing = getattr(self, "_settings_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return

        dialog = ctk.CTkToplevel(self)
        self._settings_window = dialog
        dialog.title("BiliDL Settings")
        dialog.geometry("520x610")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()
        ctk.CTkLabel(
            dialog, text="Settings", font=("Segoe UI", 20, "bold"), text_color=ACCENT,
        ).pack(anchor="w", padx=24, pady=(20, 12))
        show_welcome = tk.BooleanVar(value=self._settings.get("show_welcome", True))
        ctk.CTkCheckBox(
            dialog, text="Show the welcome tutorial at startup", variable=show_welcome,
            font=("Segoe UI", 11), text_color=TEXT, fg_color=ACCENT,
            hover_color="#ff8fb3",
        ).pack(anchor="w", padx=24, pady=(0, 12))

        ctk.CTkLabel(
            dialog, text="Subtitle translator", font=("Segoe UI", 12, "bold"),
            text_color=TEXT,
        ).pack(anchor="w", padx=24, pady=(4, 4))
        translator_var = tk.StringVar(
            value=subs_mod.TRANSLATORS[self._settings["translator"]]
        )
        ctk.CTkOptionMenu(
            dialog, values=list(subs_mod.TRANSLATORS.values()),
            variable=translator_var, width=220, height=30,
            fg_color="#0d0f13", button_color="#2a2e37",
            button_hover_color="#343945", text_color=TEXT,
        ).pack(anchor="w", padx=24)

        def key_field(label: str, key: str, masked: bool = True) -> tk.StringVar:
            ctk.CTkLabel(
                dialog, text=label, font=("Segoe UI", 11), text_color=MUTED,
                anchor="w",
            ).pack(fill="x", padx=24, pady=(10, 2))
            var = tk.StringVar(value=self._settings.get(key, ""))
            ctk.CTkEntry(
                dialog, textvariable=var, height=32, fg_color="#0d0f13",
                border_color="#2a2e37", text_color=TEXT,
                show="*" if masked else "",
            ).pack(fill="x", padx=24)
            return var

        deepl_var = key_field("DeepL free API key", "deepl_key")
        microsoft_var = key_field("Microsoft Translator API key (free tier)", "microsoft_key")
        region_var = key_field("Microsoft region (e.g. eastus2; leave empty if unsure)",
                               "microsoft_region", masked=False)
        ctk.CTkLabel(
            dialog,
            text=("Keys are stored only on this PC in settings.json. Get a free DeepL key at "
                  "deepl.com/pro-api, and a free Microsoft key from an Azure Translator resource."),
            font=("Segoe UI", 10), text_color=MUTED, anchor="w", justify="left",
            wraplength=460,
        ).pack(fill="x", padx=24, pady=(14, 0))

        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(fill="x", padx=24, pady=(16, 20))

        def close(open_tutorial=False):
            self._settings["show_welcome"] = show_welcome.get()
            self._settings["deepl_key"] = deepl_var.get().strip()
            self._settings["microsoft_key"] = microsoft_var.get().strip()
            self._settings["microsoft_region"] = region_var.get().strip()
            engine = next(
                (k for k, v in subs_mod.TRANSLATORS.items() if v == translator_var.get()),
                "google",
            )
            self._set_translator(engine)
            self._settings_window = None
            dialog.destroy()
            if open_tutorial:
                self.after(100, self._show_welcome_tutorial)

        ctk.CTkButton(
            buttons, text="View tutorial", width=130, height=34,
            fg_color="#2a2e37", hover_color="#343945",
            command=lambda: close(True),
        ).pack(side="left")
        ctk.CTkButton(
            buttons, text="Save", width=90, height=34,
            fg_color=ACCENT, hover_color="#ff8fb3",
            command=close,
        ).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", close)

    def _build_ui(self):
        # header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=24, pady=(20, 8))
        ctk.CTkLabel(
            header, text="BiliDL", font=("Segoe UI", 30, "bold"),
            text_color=ACCENT,
        ).pack(side="left")
        ctk.CTkLabel(
            header, text="  Bilibili downloader + English subtitles",
            font=("Segoe UI", 13), text_color=MUTED,
        ).pack(side="left", pady=(10, 0))
        ctk.CTkButton(
            header, text="Settings", width=96, height=30,
            fg_color="#2a2e37", hover_color="#343945",
            command=self._open_settings,
        ).pack(side="right", pady=(8, 0))

        # URL card
        card = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        card.pack(fill="x", padx=24, pady=8) 
        ctk.CTkLabel(card, text="Video / Playlist URL", font=("Segoe UI", 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=16, pady=(14, 4))

        url_row = ctk.CTkFrame(card, fg_color="transparent")
        url_row.pack(fill="x", padx=16, pady=(0, 14))
        self.url_var = tk.StringVar()
        self.url_entry = ctk.CTkEntry(
            url_row, textvariable=self.url_var, height=38,
            placeholder_text="https://www.bilibili.com/video/BV...  or  b23.tv/...",
            fg_color="#0d0f13", border_color="#2a2e37", text_color=TEXT,
            font=("Segoe UI", 11),
        )
        self.url_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.url_entry.bind("<Return>", lambda e: self._probe())
        ctk.CTkButton(
            url_row, text="Check", width=90, height=38, fg_color="#2a2e37",
            hover_color="#343945", command=self._probe,
        ).pack(side="left")
        self.playlist_btn = ctk.CTkButton(
            url_row, text="Play in browser", width=126, height=38,
            fg_color="#2a2e37", hover_color="#343945",
            command=self._open_playlist_browser, state="disabled",
        )
        self.playlist_btn.pack(side="left", padx=(8, 0))

        self.info_label = ctk.CTkLabel(
            card, text="", font=("Segoe UI", 11), text_color=MUTED,
            anchor="w", justify="left",
        )
        self.info_label.configure(wraplength=730)
        self.info_label.pack(fill="x", padx=16, pady=(0, 14))

        # options card
        opt = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        opt.pack(fill="x", padx=24, pady=8)

        ctk.CTkLabel(opt, text="Download mode", font=("Segoe UI", 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=16, pady=(14, 6))

        self.mode_var = tk.StringVar(value="video")
        modes = ctk.CTkFrame(opt, fg_color="transparent")
        modes.pack(fill="x", padx=16, pady=(0, 10))
        for val, label in (
            ("video", "Video — max resolution"),
            ("audio", "Audio only — max quality"),
            ("playlist", "Playlist"),
        ):
            ctk.CTkRadioButton(
                modes, text=label, variable=self.mode_var, value=val,
                font=("Segoe UI", 11), text_color=TEXT,
                fg_color=ACCENT, hover_color="#ff8fb3",
                command=self._sync_options,
            ).pack(side="left", padx=(0, 18))

        ctk.CTkLabel(opt, text="English subtitles", font=("Segoe UI", 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=16, pady=(6, 2))

        self.subs_var = tk.BooleanVar(value=True)
        self.embed_var = tk.BooleanVar(value=True)
        sub_row = ctk.CTkFrame(opt, fg_color="transparent")
        sub_row.pack(fill="x", padx=16, pady=(0, 4))
        self.subs_check = ctk.CTkCheckBox(
            sub_row, text="Translate Chinese subtitles → English",
            variable=self.subs_var, font=("Segoe UI", 11), text_color=TEXT,
            fg_color=ACCENT, hover_color="#ff8fb3", command=self._sync_options,
        )
        self.subs_check.pack(side="left", padx=(0, 18))
        self.embed_check = ctk.CTkCheckBox(
            sub_row, text="Embed into video file",
            variable=self.embed_var, font=("Segoe UI", 11), text_color=TEXT,
            fg_color=ACCENT, hover_color="#ff8fb3",
        )
        self.embed_check.pack(side="left")

        ctk.CTkLabel(
            opt,
            text="Single videos/audio only. If subtitles are unavailable, Whisper transcribes locally; first use downloads a model.",
            font=("Segoe UI", 10), text_color=MUTED, anchor="w", justify="left", wraplength=730,
        ).pack(fill="x", padx=16, pady=(0, 4))

        whisper_row = ctk.CTkFrame(opt, fg_color="transparent")
        whisper_row.pack(fill="x", padx=16, pady=(4, 14))
        ctk.CTkLabel(whisper_row, text="Whisper model:", font=("Segoe UI", 11),
                     text_color=MUTED).pack(side="left")
        self.whisper_var = tk.StringVar(value="small")
        self.whisper_menu = ctk.CTkOptionMenu(
            whisper_row, values=["tiny", "base", "small", "medium"],
            variable=self.whisper_var, width=110, height=28,
            fg_color="#0d0f13", button_color="#2a2e37",
            button_hover_color="#343945", text_color=TEXT,
        )
        self.whisper_menu.pack(side="left", padx=8)

        ctk.CTkLabel(whisper_row, text="Translator:", font=("Segoe UI", 11),
                     text_color=MUTED).pack(side="left", padx=(24, 0))
        self.translator_var = tk.StringVar(
            value=subs_mod.TRANSLATORS[self._settings["translator"]]
        )
        self.translator_menu = ctk.CTkOptionMenu(
            whisper_row, values=list(subs_mod.TRANSLATORS.values()),
            variable=self.translator_var, width=170, height=28,
            fg_color="#0d0f13", button_color="#2a2e37",
            button_hover_color="#343945", text_color=TEXT,
            command=self._on_translator_pick,
        )
        self.translator_menu.pack(side="left", padx=8)

        # output + ffmpeg card
        low = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        low.pack(fill="x", padx=24, pady=8)

        dir_row = ctk.CTkFrame(low, fg_color="transparent")
        dir_row.pack(fill="x", padx=16, pady=(14, 8))
        ctk.CTkLabel(dir_row, text="Save to:", font=("Segoe UI", 11),
                     text_color=MUTED).pack(side="left")
        self.dir_label = ctk.CTkLabel(dir_row, text=self.output_dir,
                                      font=("Segoe UI", 11), text_color=TEXT,
                                      anchor="w")
        self.dir_label.pack(side="left", fill="x", expand=True, padx=8)
        ctk.CTkButton(
            dir_row, text="Browse", width=90, height=30,
            fg_color="#2a2e37", hover_color="#343945",
            command=self._pick_dir,
        ).pack(side="left")

        ff_row = ctk.CTkFrame(low, fg_color="transparent")
        ff_row.pack(fill="x", padx=16, pady=(0, 14))
        self.ff_label = ctk.CTkLabel(ff_row, text="ffmpeg: checking...",
                                     font=("Segoe UI", 11), text_color=MUTED)
        self.ff_label.pack(side="left")
        self.ff_btn = ctk.CTkButton(
            ff_row, text="Download ffmpeg", width=150, height=28,
            fg_color="#2a2e37", hover_color="#343945",
            command=self._download_ffmpeg, state="disabled",
        )
        self.ff_btn.pack(side="right")

        # progress
        prog = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        prog.pack(fill="x", padx=24, pady=8)
        self.status_var = tk.StringVar(value="Ready")
        ctk.CTkLabel(prog, textvariable=self.status_var, font=("Segoe UI", 12, "bold"),
                     text_color=TEXT, anchor="w").pack(fill="x", padx=16, pady=(12, 2))
        self.progress = ctk.CTkProgressBar(
            prog, height=10, corner_radius=5, fg_color="#0d0f13",
            progress_color=ACCENT,
        )
        self.progress.pack(fill="x", padx=16, pady=(4, 10))
        self.progress.set(0)

        self.log = ctk.CTkTextbox(
            self, height=140, fg_color="#0d0f13", text_color=MUTED,
            font=("Consolas", 10), corner_radius=10,
        )
        self.log.pack(fill="both", expand=True, padx=24, pady=(0, 8))
        self.log.configure(state="disabled")

        # bottom bar
        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(fill="x", padx=24, pady=(0, 16))
        ctk.CTkButton(
            bottom, text="Open output folder", width=160, height=36,
            fg_color="#2a2e37", hover_color="#343945",
            command=lambda: os.startfile(self.output_dir),
        ).pack(side="right", padx=(8, 0))
        self.dl_btn = ctk.CTkButton(
            bottom, text="Download", width=200, height=40,
            font=("Segoe UI", 14, "bold"), fg_color=ACCENT,
            hover_color="#ff8fb3", command=self._start_download,
        )
        self.dl_btn.pack(side="right")
        self.stop_btn = ctk.CTkButton(
            bottom, text="Stop", width=96, height=36,
            fg_color="#8d334e", hover_color="#a94360",
            command=self._cancel_download, state="disabled",
        )
        self.stop_btn.pack(side="right", padx=(0, 16))
        self._sync_options()

    def _sync_options(self):
        enabled = self.mode_var.get() != "playlist"
        subs = enabled and self.subs_var.get()
        self.subs_check.configure(state="normal" if enabled else "disabled")
        self.embed_check.configure(state="normal" if subs and self.mode_var.get() == "video" else "disabled")
        self.whisper_menu.configure(state="normal" if subs else "disabled")
        self.translator_menu.configure(state="normal" if subs else "disabled")

    # ------------------------------------------------------------ helpers

    def _log(self, msg: str):
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "status":
                    self._last_status = payload
                    self.status_var.set(payload)
                elif kind == "progress":
                    self._got_pct = payload is not None
                    if payload is not None:
                        self.progress.set(max(0.0, min(1.0, payload)))
                elif kind == "info":
                    probe_id, url, msg, info = payload
                    if probe_id == self._probe_id and url == self.url_var.get().strip():
                        self.info_label.configure(text=msg)
                        self._playlist_info = info if info and info.is_playlist and info.playlist_items else None
                        self._playlist_url = url if self._playlist_info else ""
                        self.playlist_btn.configure(state="normal" if self._playlist_info else "disabled")
                elif kind == "ffmpeg":
                    self._set_ffmpeg_status(*payload)
                elif kind == "ffmpeg_done":
                    self._installing = False
                    self._set_ffmpeg_status(*payload)
                    self.dl_btn.configure(state="normal")
                    self.status_var.set("Ready" if payload[0] else "ffmpeg installation failed — see log")
                elif kind == "done":
                    self._finish(*payload)
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _animate_progress(self):
        """ffmpeg downloads don't report percentages — animate an
        indeterminate bar and append elapsed time to the status."""
        if self._busy and not self._got_pct:
            t = time.time() - self._dl_start
            mm, ss = int(t // 60), int(t % 60)
            # smooth back-and-forth sweep
            phase = (t * 0.8) % 2.0
            pos = phase if phase < 1 else 2 - phase
            self.progress.set(0.05 + 0.9 * pos)
            if self._last_status.startswith(("Downloading", "Merging")):
                self.status_var.set(f"{self._last_status}  ({mm:02d}:{ss:02d})")
        self.after(200, self._animate_progress)

    def _set_ffmpeg_status(self, found: bool, path: str):
        self.ff_btn.configure(state="disabled" if found or self._busy or self._installing else "normal",
                              text="Installed" if found else "Download ffmpeg")
        if found:
            self.ff_label.configure(text="ffmpeg: installed", text_color="#7CFC98")
        else:
            self.ff_label.configure(
                text="ffmpeg: not found — needed for max quality & subtitles",
                text_color="#FFB347",
            )

    def _refresh_ffmpeg_status(self):
        p = ffmpeg_mod.find_ffmpeg()
        self.q.put(("ffmpeg", (bool(p), p or "")))

    def _on_close(self):
        if self._busy or self._installing:
            if not messagebox.askyesno("BiliDL", "A job is running. Close anyway? Partial files may remain."):
                return
        self.destroy()

    def _pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.output_dir)
        if d:
            self.output_dir = d
            self.dir_label.configure(text=d)

    # ------------------------------------------------------------ actions

    def _probe(self):
        url = self.url_var.get().strip()
        if not downloader.is_bilibili_url(url):
            messagebox.showwarning("BiliDL", "That doesn't look like a Bilibili URL.")
            return
        self._probe_id += 1
        probe_id = self._probe_id
        self._playlist_info = None
        self._playlist_url = ""
        self.playlist_btn.configure(state="disabled")
        self.info_label.configure(text="Fetching info...")

        def work():
            try:
                info = downloader.probe(
                    url, log_cb=lambda msg: self.q.put(("log", msg)))
                dur = f"{int(info.duration // 60)}:{int(info.duration % 60):02d}"
                txt = f"{info.title}\n{info.uploader} • {dur}"
                if info.is_playlist and info.playlist_count:
                    txt += f" • playlist ({info.playlist_count} items)"
                self.q.put(("info", (probe_id, url, txt, info)))
                self.q.put(("log", f"[info] {info.title} — {info.uploader}"))
            except Exception as e:
                self.q.put(("info", (probe_id, url, f"Error: {e}", None)))
                self.q.put(("log", f"[error] probe failed: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def _open_playlist_browser(self):
        info = self._playlist_info
        if not info or self._playlist_url != self.url_var.get().strip():
            messagebox.showinfo("BiliDL", "Check the playlist URL first.")
            return
        page = downloader.write_playlist_player_page(info, self.output_dir)
        if not page:
            messagebox.showwarning("BiliDL", "Could not create a browser player for this playlist.")
            return
        self._log(f"[playlist] browser player: {page}")
        webbrowser.open_new_tab(Path(page).as_uri())

    def _download_ffmpeg(self):
        if self._busy or self._installing:
            return
        self._installing = True
        self.dl_btn.configure(state="disabled")
        self.ff_btn.configure(state="disabled", text="Downloading...")

        def work():
            try:
                path = ffmpeg_mod.download_ffmpeg(
                    progress_cb=lambda d, t: self.q.put(
                        ("status", f"Downloading ffmpeg... {d / 1e6:.0f}/{(t or 1) / 1e6:.0f} MB")
                    )
                )
                self.q.put(("ffmpeg_done", (bool(path), path or "")))
                self.q.put(("log", f"[ffmpeg] installed at {path}"))
            except Exception as e:
                self.q.put(("ffmpeg_done", (False, "")))
                self.q.put(("log", f"[error] ffmpeg download failed: {e}"))


        threading.Thread(target=work, daemon=True).start()

    def _start_download(self):
        if self._busy or self._installing:
            return
        url = self.url_var.get().strip()
        if not downloader.is_bilibili_url(url):
            messagebox.showwarning("BiliDL", "Enter a valid Bilibili URL first.")
            return

        mode = self.mode_var.get()
        if mode == "audio" and not ffmpeg_mod.find_ffmpeg():
            messagebox.showwarning("BiliDL", "MP3 extraction requires ffmpeg. Install it first.")
            return
        engine = next(
            (k for k, v in subs_mod.TRANSLATORS.items()
             if v == self.translator_var.get()),
            "google",
        )
        if mode != "playlist" and self.subs_var.get() and engine in ("deepl", "microsoft"):
            key, _ = self._translation_credentials(engine)
            if not key:
                messagebox.showwarning(
                    "BiliDL",
                    f"{subs_mod.TRANSLATORS[engine]} needs a free API key. "
                    "Add it in Settings, or pick Google/MyMemory.",
                )
                return
        job = DownloadJob(url, mode, self.output_dir, self.subs_var.get(),
                          self.embed_var.get(), self.whisper_var.get(), engine)
        self.ff_btn.configure(state="disabled")
        self._cancel_event.clear()
        self._busy = True
        self._dl_start = time.time()
        self._got_pct = False
        self._last_status = ""
        self.dl_btn.configure(state="disabled", text="Working...")
        self.stop_btn.configure(state="normal", text="Stop")
        self.progress.set(0)
        self.q.put(("status", "Preparing playlist..." if mode == "playlist" else "Starting download..."))
        self.q.put(("log", f"[download] {url}  mode={mode}"))

        threading.Thread(
            target=self._download_worker, args=(job,), daemon=True
        ).start()

    def _download_worker(self, job: DownloadJob):
        try:
            self._run_download(job)
        except Exception as exc:
            self.q.put(("log", f"[error] {exc}"))
            if self._cancel_event.is_set():
                self.q.put(("done", (False, "Cancelled — partial files may remain")))
            else:
                self.q.put(("done", (False, f"Download failed: {exc}")))

    def _run_download(self, job: DownloadJob):
        url, mode = job.url, job.mode
        ffmpeg_path = ffmpeg_mod.find_ffmpeg()
        if not ffmpeg_path:
            self.q.put(("log", "[warn] ffmpeg not found — muxing/subtitles may fail. "
                                "Click 'Download ffmpeg'."))

        def progress(status, pct, detail):
            if status == "downloading":
                self.q.put(("progress", pct / 100.0))
                label = f"Downloading... {pct:.0f}%"
                if detail:
                    label += f" · {detail}"
                self.q.put(("status", label))
            else:
                label = "Merging / processing..."
                if detail:
                    label += f" · {detail}"
                self.q.put(("status", label))
                self.q.put(("progress", None))

        result = downloader.download(
            url, mode, job.output_dir, progress, cancel_event=self._cancel_event,
            log_cb=lambda msg: self.q.put(("log", msg)))

        if result.cancelled or self._cancel_event.is_set():
            self.q.put(("done", (False, "Cancelled — partial files may remain")))
            return

        if result.error:
            self.q.put(("log", f"[error] {result.error}"))
            self.q.put(("done", (False, "Download failed")))
            return

        self.q.put(("log", f"[done] {len(result.files)} file(s) downloaded"))
        for f in result.files:
            self.q.put(("log", f"  -> {f}"))
        if result.playlist_file:
            self.q.put(("log", f"[playlist] VLC playlist: {result.playlist_file}"))

        # subtitles pipeline — only for single videos
        if job.subtitles and mode != "playlist" and len(result.files) == 1:
            self._subtitles_worker(result.webpage_url or url, result.files, ffmpeg_path, job)
            return  # subtitles worker calls _finish

        if job.subtitles and mode != "playlist" and len(result.files) > 1:
            self.q.put(("done", (True, "Media saved; select individual videos for subtitles")))
        else:
            self.q.put(("done", (True, f"Done — saved to {job.output_dir}")))

    def _subtitles_worker(self, url: str, files: list[str], ffmpeg_path, job: DownloadJob):
        def check_cancelled():
            if self._cancel_event.is_set():
                raise downloader.DownloadCancelled()

        self.q.put(("status", "Fetching subtitles..."))
        self.q.put(("progress", None))
        try:
            check_cancelled()
            cues = None
            try:
                bvid, aid = subs_mod._extract_ids(url)
                page = int(parse_qs(urlsplit(url).query).get("p", ["1"])[0])
                cid = subs_mod.get_cid(bvid, aid, page)
                if cid:
                    track = subs_mod.pick_chinese_track(subs_mod.fetch_subtitle_list(bvid, aid, cid))
                    if track:
                        self.q.put(("log", f"[subs] found track: {track.get('lan_doc') or track.get('lan')}"))
                        cues = subs_mod.download_subtitle_json(track["subtitle_url"])
            except Exception as exc:
                self.q.put(("log", f"[subs] API unavailable: {exc}"))
            check_cancelled()
            if not cues:
                self.q.put(("log", "[subs] no usable track — trying Whisper"))

            video = next((f for f in files if f.lower().endswith((".mp4", ".mkv", ".webm"))), None)
            audio = next((f for f in files if f.lower().endswith((".mp3", ".m4a", ".flac", ".wav", ".ogg"))), None)

            if not cues:
                src = audio or video
                if not src:
                    raise RuntimeError("no media file to transcribe")
                self.q.put(("status", "Transcribing with Whisper (this can take a while)..."))
                model = job.whisper_model
                cues, lang = subs_mod.transcribe_to_cues(
                    src, model_size=model,
                    progress_cb=lambda e: (check_cancelled(), self.q.put(("status", f"Transcribing... {int(e)}s"))),
                )
                check_cancelled()
                self.q.put(("log", f"[whisper] detected language: {lang}, {len(cues)} segments"))
            else:
                lang = "zh"

            if not cues:
                raise RuntimeError("no speech/subtitles detected")

            translator_name = subs_mod.TRANSLATORS.get(job.translator, job.translator)
            api_key, region = self._translation_credentials(job.translator)
            self.q.put(("log", f"[subs] translator: {translator_name}"))
            self.q.put(("status", f"Translating with {translator_name}..."))
            source_lang = "zh-CN" if lang in ("zh", "") else lang
            translate_progress = lambda d, t: (check_cancelled(), self.q.put((
                "status", f"Translating... {d}/{t}")))
            try:
                cues = subs_mod.translate_cues(
                    cues, source=source_lang, target="en",
                    progress_cb=translate_progress,
                    engine=job.translator, api_key=api_key, region=region,
                )
            except Exception as exc:
                if job.translator != "google" or self._cancel_event.is_set():
                    raise
                self.q.put(("log", f"[subs] Google failed: {exc}"))
                self.q.put(("log", "[subs] retrying with MyMemory"))
                cues = subs_mod.translate_cues(
                    cues, source=source_lang, target="en",
                    progress_cb=translate_progress, engine="mymemory",
                )
            check_cancelled()

            # write sidecar files next to the video
            check_cancelled()
            base = os.path.splitext(video or files[0])[0]
            srt_path = base + ".en.srt"
            ass_path = base + ".en.ass"
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(subs_mod.cues_to_srt(cues))
            with open(ass_path, "w", encoding="utf-8") as f:
                f.write(subs_mod.cues_to_ass(cues))
            self.q.put(("log", f"[subs] wrote {srt_path}"))
            self.q.put(("log", f"[subs] wrote {ass_path}"))

            if job.embed and video and ffmpeg_path:
                self.q.put(("status", "Embedding subtitles..."))
                embedded = subs_mod.embed_subtitles(video, srt_path, ffmpeg_path)
                check_cancelled()
                if embedded:
                    self.q.put(("log", f"[subs] embedded -> {embedded}"))
                else:
                    self.q.put(("log", "[subs] embed failed; sidecar files still saved"))
                    self.q.put(("done", (True, "Done — sidecar subtitles saved; embedding failed")))
                    return

            if job.embed and video and not ffmpeg_path:
                self.q.put(("done", (True, "Done — sidecar subtitles saved; ffmpeg missing")))
            else:
                self.q.put(("done", (True, "Done — subtitles ready")))
        except Exception as e:
            if self._cancel_event.is_set():
                self.q.put(("done", (False, "Cancelled — partial files may remain")))
            else:
                self.q.put(("log", f"[subs error] {e}"))
                self.q.put(("done", (True, f"Download done; subtitles failed: {e}")))

    def _cancel_download(self):
        if not self._busy or self._cancel_event.is_set():
            return
        self._cancel_event.set()
        self.stop_btn.configure(state="disabled", text="Stopping...")
        self.status_var.set("Stopping current download/merge...")
        self._log("[cancel] Stop requested; waiting for the active operation to exit...")

    def _finish(self, ok: bool, msg: str):
        self._busy = False
        self.stop_btn.configure(state="disabled", text="Stop")
        self._got_pct = True  # stop the indeterminate animation
        self.dl_btn.configure(state="normal", text="Download")
        self._refresh_ffmpeg_status()
        self.progress.set(1.0 if ok else 0.0)
        self._last_status = msg
        self.status_var.set(msg)
        self.q.put(("log", f"== {msg} =="))


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("BiliDL.Downloader")
        except (AttributeError, OSError):
            pass
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()