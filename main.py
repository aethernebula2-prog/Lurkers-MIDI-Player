
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import threading
import time
import json
from bisect import bisect_left
from pathlib import Path

import mido
from pynput.mouse import Controller, Button
from pynput.keyboard import GlobalHotKeys


# =========================
# Configuration
# =========================

CONFIG_FILE = Path(__file__).with_name("config.json")

LOW_NOTE = 60       # C4
HIGH_NOTE = 84      # C6

BLACK_KEYS = {1, 3, 6, 8, 10}

NOTE_NAMES = [
    "C", "C#", "D", "D#", "E", "F",
    "F#", "G", "G#", "A", "A#", "B"
]

DEFAULT_CONFIG = {
    "x": 500,
    "y": 150,
    "width": 343,
    "height": 500,
    "white_ratio": 0.78,
    "black_ratio": 0.29,
    "minus_x": None,
    "minus_y": None,
    "plus_x": None,
    "plus_y": None
}

mouse = Controller()


def note_name(note):
    octave = note // 12 - 1
    return f"{NOTE_NAMES[note % 12]}{octave}"


def load_config():
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r") as f:
                data = json.load(f)
            return {**DEFAULT_CONFIG, **data}
        except Exception:
            pass

    return DEFAULT_CONFIG.copy()


def save_config(config):
    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=4)


# =========================
# Main application
# =========================

class PianoPlayer:

    def __init__(self, root):
        self.root = root
        self.root.tk.call("tk", "scaling", 1.0)
        self.root.title("MIDI Piano Player")
        self.root.geometry("390x610")
        self.root.minsize(350, 500)
        self.root.resizable(False, False)

        self.cfg = load_config()

        self.midi_events = []
        self.track_events = []       # One event list per MIDI track
        self.track_vars = []         # Checkbox state for each track
        self.track_labels = []
        self.play_events = []
        self.play_event_times = []
        self.midi_duration = 0.0
        self.midi_name = "No MIDI selected"
        self.position_seconds = 0.0
        self.seek_lock = threading.Lock()
        self.seek_request = None
        self.updating_seek_ui = False
        self.seek_dragging = False

        self.stop_event = threading.Event()
        self.playing = False
        self.current_low_note = 60  # 游戏初始音域 C4-C6
        self.pending_capture = None

        self.build_ui()
        self.build_overlay()

        # Global emergency-stop shortcuts (work even when this window is in the background)
        self.hotkey_listener = GlobalHotKeys({
            '<f8>': self.emergency_stop,
            '<esc>': self.emergency_stop,
            '<f6>': self.capture_minus_position,
            '<f7>': self.capture_plus_position,
        })
        self.hotkey_listener.start()

    # =====================
    # Main UI
    # =====================

    def build_ui(self):

        main = ttk.Frame(self.root, padding=12)
        main.pack(fill="both", expand=True)

        ttk.Label(
            main,
            text="MIDI Piano Player",
            font=("Arial", 15, "bold")
        ).pack(pady=(0, 10))

        self.file_label = ttk.Label(
            main,
            text=self.midi_name
        )
        self.file_label.pack(pady=(2, 0))

        # Seek bar directly below the MIDI title. It becomes active after loading.
        self.seek_scale = ttk.Scale(
            main,
            from_=0,
            to=1,
            orient="horizontal",
            command=self.on_seek,
            state="disabled"
        )
        self.seek_scale.pack(fill="x", pady=(5, 0))
        self.seek_scale.bind("<ButtonPress-1>", self.seek_drag_start)
        self.seek_scale.bind("<ButtonRelease-1>", self.seek_drag_end)

        self.time_label = ttk.Label(main, text="00:00 / 00:00", font=("Arial", 8))
        self.time_label.pack(pady=(0, 4))

        ttk.Button(
            main,
            text="Import MIDI",
            command=self.load_midi
        ).pack(fill="x", pady=4)

        speed_frame = ttk.Frame(main)
        speed_frame.pack(pady=6)

        ttk.Label(
            speed_frame,
            text="Speed:"
        ).pack(side="left", padx=5)

        self.speed = tk.StringVar(value="1.0")

        ttk.Combobox(
            speed_frame,
            textvariable=self.speed,
            values=[f"{step / 10:.1f}" for step in range(5, 16)],
            width=8,
            state="readonly"
        ).pack(side="left")

        transpose_frame = ttk.Frame(main)
        transpose_frame.pack(pady=(0, 5))

        ttk.Label(transpose_frame, text="Transpose:").pack(side="left", padx=(0, 6))
        self.transpose = tk.IntVar(value=0)
        ttk.Button(
            transpose_frame, text="−1", width=4,
            command=lambda: self.change_transpose(-1)
        ).pack(side="left", padx=2)
        self.transpose_label = ttk.Label(
            transpose_frame, text="0 semitones", width=12, anchor="center"
        )
        self.transpose_label.pack(side="left", padx=2)
        ttk.Button(
            transpose_frame, text="+1", width=4,
            command=lambda: self.change_transpose(1)
        ).pack(side="left", padx=2)

        # Track selection area (scrollable for MIDI files with many tracks)
        track_header = ttk.Frame(main)
        track_header.pack(fill="x", pady=(7, 2))

        ttk.Label(
            track_header,
            text="MIDI Tracks (select the tracks to play):",
            font=("Arial", 9, "bold")
        ).pack(side="left")

        self.select_all_button = ttk.Button(
            track_header, text="All", width=5,
            command=self.select_all_tracks
        )
        self.select_all_button.pack(side="right", padx=(3, 0))

        self.select_none_button = ttk.Button(
            track_header, text="None", width=5,
            command=self.select_no_tracks
        )
        self.select_none_button.pack(side="right")

        track_container = ttk.Frame(main)
        track_container.pack(fill="both", expand=True, pady=(0, 5))

        self.track_canvas = tk.Canvas(
            track_container, height=105, highlightthickness=1,
            highlightbackground="#aaaaaa"
        )
        track_scrollbar = ttk.Scrollbar(
            track_container, orient="vertical",
            command=self.track_canvas.yview
        )
        self.track_list_frame = ttk.Frame(self.track_canvas)
        self.track_window = self.track_canvas.create_window(
            (0, 0), window=self.track_list_frame, anchor="nw"
        )
        self.track_list_frame.bind(
            "<Configure>",
            lambda event: self.track_canvas.configure(
                scrollregion=self.track_canvas.bbox("all")
            )
        )
        self.track_canvas.bind(
            "<Configure>",
            lambda event: self.track_canvas.itemconfigure(
                self.track_window, width=event.width
            )
        )
        self.track_canvas.configure(yscrollcommand=track_scrollbar.set)
        self.track_canvas.pack(side="left", fill="both", expand=True)
        track_scrollbar.pack(side="right", fill="y")

        ttk.Button(
            main,
            text="Show / Calibrate Piano",
            command=self.toggle_overlay
        ).pack(fill="x", pady=5)

        range_cal_frame = ttk.Frame(main)
        range_cal_frame.pack(fill="x", pady=3)

        ttk.Button(
            range_cal_frame,
            text="Set − position",
            command=lambda: self.arm_position_capture("minus")
        ).pack(side="left", expand=True, fill="x", padx=2)

        ttk.Button(
            range_cal_frame,
            text="Set + position",
            command=lambda: self.arm_position_capture("plus")
        ).pack(side="left", expand=True, fill="x", padx=2)

        ttk.Label(
            main,
            text="Hover over game − / +, then press F6 / F7",
            font=("Arial", 8)
        ).pack(pady=(0, 3))

        test_frame = ttk.Frame(main)
        test_frame.pack(pady=5)

        for note in [60, 61, 62]:
            ttk.Button(
                test_frame,
                text=note_name(note),
                command=lambda n=note: self.test_note(n)
            ).pack(side="left", padx=3)

        control_frame = ttk.Frame(main)
        control_frame.pack(fill="x", pady=4)

        ttk.Button(
            control_frame,
            text="PLAY",
            command=self.play
        ).pack(side="left", expand=True, fill="x", padx=3)

        ttk.Button(
            control_frame,
            text="STOP",
            command=self.stop
        ).pack(side="left", expand=True, fill="x", padx=3)

        self.status = ttk.Label(
            main,
            text="Ready"
        )
        self.status.pack(pady=5)

    @staticmethod
    def format_time(seconds):
        seconds = max(0, int(seconds))
        minutes, secs = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def update_seek_ui(self, seconds):
        """Update the seek slider and time display on Tk's main thread."""
        seconds = max(0.0, min(float(seconds), self.midi_duration))
        if not self.seek_dragging:
            self.position_seconds = seconds
        self.updating_seek_ui = True
        try:
            if not self.seek_dragging:
                self.seek_scale.set(seconds)
            self.time_label.config(
                text=f"{self.format_time(seconds)} / {self.format_time(self.midi_duration)}"
            )
        finally:
            self.updating_seek_ui = False

    def seek_drag_start(self, event=None):
        self.seek_dragging = True

    def seek_drag_end(self, event=None):
        self.seek_dragging = False
        if self.track_events:
            try:
                target = float(self.seek_scale.get())
                self.position_seconds = max(0.0, min(target, self.midi_duration))
                if self.playing:
                    with self.seek_lock:
                        self.seek_request = self.position_seconds
            except (TypeError, ValueError):
                pass

    def on_seek(self, value):
        if self.updating_seek_ui or not self.track_events:
            return
        try:
            target = max(0.0, min(float(value), self.midi_duration))
        except (TypeError, ValueError):
            return

        self.position_seconds = target
        self.time_label.config(
            text=f"{self.format_time(target)} / {self.format_time(self.midi_duration)}"
        )

        if self.playing:
            # The playback thread applies the most recent seek request safely.
            with self.seek_lock:
                self.seek_request = target

    def change_transpose(self, amount):
        if self.playing:
            self.status.config(text="Stop playback before changing transpose")
            return
        value = max(-48, min(48, self.transpose.get() + amount))
        self.transpose.set(value)
        sign = "+" if value > 0 else ""
        self.transpose_label.config(text=f"{sign}{value} semitones")

    # =====================
    # Calibration overlay
    # =====================

    def build_overlay(self):

        self.overlay = tk.Toplevel(self.root)
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True)
        self.overlay.attributes("-alpha", 0.88)

        self.overlay.configure(bg="#333333")

        self.overlay.geometry(
            f"{self.cfg['width']}x{self.cfg['height']}"
            f"+{self.cfg['x']}+{self.cfg['y']}"
        )

        self.canvas = tk.Canvas(
            self.overlay,
            bg="#333333",
            highlightthickness=0,
            bd=0
        )

        self.canvas.pack(fill="both", expand=True)

        self.canvas.bind("<Button-1>", self.handle_press)
        self.canvas.bind("<B1-Motion>", self.handle_drag)
        self.canvas.bind("<ButtonRelease-1>", self.save_frame)

        self.overlay.withdraw()

        # Draw after Tk has calculated the Canvas size
        self.overlay.after(100, self.draw_keys)

    
    def draw_keys(self):
        self.canvas.delete("all")

        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w <= 1 or h <= 1:
            return

        white_offsets = [0, 2, 4, 5, 7, 9, 11, 12, 14, 16, 17, 19, 21, 23, 24]
        white_notes = [self.current_low_note + offset for offset in white_offsets]
        white_h = h / 15
        black_w = w * 0.58
        black_h = white_h * 0.62

        for i, note in enumerate(white_notes):
            y1 = h - (i + 1) * white_h
            y2 = h - i * white_h
            self.canvas.create_rectangle(
                0, y1, w, y2,
                fill="#eeeeee", outline="#777777", width=1
            )
            self.canvas.create_text(
                w * 0.78, (y1 + y2) / 2,
                text=note_name(note), fill="#222222", font=("Arial", 8)
            )

        for offset in range(1, 24):
            note = self.current_low_note + offset
            if note % 12 not in BLACK_KEYS:
                continue
            previous_white_offset = max(v for v in white_offsets if v < offset)
            white_index = white_offsets.index(previous_white_offset)
            center_y = h - (white_index + 1) * white_h
            y1 = center_y - black_h / 2
            y2 = center_y + black_h / 2
            self.canvas.create_rectangle(
                0, y1, black_w, y2,
                fill="#20232b", outline="#555b66", width=1
            )
            self.canvas.create_text(
                black_w * 0.5, center_y,
                text=note_name(note), fill="#ffffff", font=("Arial", 8)
            )

        self.canvas.create_rectangle(
            1, 1, w - 1, h - 1,
            outline="#999999", width=2
        )
        self.canvas.create_rectangle(
            w - 20, h - 20, w, h,
            fill="#8b7cff", outline="white", width=1
        )

    # =====================
    # Move overlay
    # =====================

    def drag_start(self, event):
        self.drag_x = event.x_root
        self.drag_y = event.y_root
        self.start_x = self.cfg["x"]
        self.start_y = self.cfg["y"]

    def drag_move(self, event):

        dx = event.x_root - self.drag_x
        dy = event.y_root - self.drag_y

        x = self.start_x + dx
        y = self.start_y + dy

        self.cfg["x"] = x
        self.cfg["y"] = y

        self.overlay.geometry(
            f"+{x}+{y}"
        )

    # =====================
    # Resize overlay
    # =====================

    def resize_start(self, event):
        self.start_x = event.x_root
        self.start_y = event.y_root

        self.start_width = self.cfg["width"]
        self.start_height = self.cfg["height"]

    def resize_move(self, event):
        dx = event.x_root - self.start_x
        dy = event.y_root - self.start_y

        self.cfg["width"] = max(100, self.start_width + dx)
        self.cfg["height"] = max(150, self.start_height + dy)

        self.overlay.geometry(
            f"{self.cfg['width']}x{self.cfg['height']}"
            f"+{self.cfg['x']}+{self.cfg['y']}"
        )

        self.draw_keys()

    def handle_press(self, event):
        margin = 30

        if (
            event.x >= self.canvas.winfo_width() - margin
            and event.y >= self.canvas.winfo_height() - margin
        ):
            self.resize_start(event)
            self.resizing = True
        else:
            self.resizing = False
            self.drag_start(event)

    def handle_drag(self, event):
        if self.resizing:
            self.resize_move(event)
        else:
            self.drag_move(event)

    def save_frame(self, event=None):

        self.cfg["x"] = self.overlay.winfo_x()
        self.cfg["y"] = self.overlay.winfo_y()
        self.cfg["width"] = self.overlay.winfo_width()
        self.cfg["height"] = self.overlay.winfo_height()

        save_config(self.cfg)

    def toggle_overlay(self):

        if self.overlay.state() == "withdrawn":
            self.overlay.deiconify()
            self.overlay.lift()
            self.overlay.after(100, self.draw_keys)
        else:
            self.save_frame()
            self.overlay.withdraw()

    def arm_position_capture(self, target):
        if self.playing:
            return
        self.pending_capture = target
        symbol = "−" if target == "minus" else "+"
        hotkey = "F6" if target == "minus" else "F7"
        self.status.config(text=f"Hover over game {symbol}, then press {hotkey}")

    def capture_minus_position(self):
        self._capture_range_position("minus")

    def capture_plus_position(self):
        self._capture_range_position("plus")

    def _capture_range_position(self, target):
        if self.pending_capture != target:
            return
        x, y = mouse.position
        self.cfg[f"{target}_x"] = int(x)
        self.cfg[f"{target}_y"] = int(y)
        self.pending_capture = None
        save_config(self.cfg)
        symbol = "−" if target == "minus" else "+"
        self.root.after(0, lambda: self.status.config(
            text=f"Saved {symbol} position: {int(x)}, {int(y)}"
        ))

    def click_range_button(self, target):
        x = self.cfg.get(f"{target}_x")
        y = self.cfg.get(f"{target}_y")
        if x is None or y is None:
            symbol = "−" if target == "minus" else "+"
            raise RuntimeError(f"请先校准游戏的 {symbol} 按钮位置")
        if self.stop_event.is_set():
            return False
        mouse.position = (int(x), int(y))
        mouse.click(Button.left, 1)
        if target == "minus":
            self.current_low_note -= 12
        else:
            self.current_low_note += 12
        # 等待游戏完成音域切换，再点击琴键
        if self.stop_event.wait(0.15):
            return False
        return True

    def ensure_note_in_range(self, note):
        while note < self.current_low_note:
            if not self.click_range_button("minus"):
                return False
        while note > self.current_low_note + 24:
            if not self.click_range_button("plus"):
                return False
        return not self.stop_event.is_set()

    # =====================
    # Note coordinates
    # =====================

    
    def note_position(self, note):
        white_offsets = [0, 2, 4, 5, 7, 9, 11, 12, 14, 16, 17, 19, 21, 23, 24]
        relative = note - self.current_low_note

        w = self.cfg["width"]
        h = self.cfg["height"]
        white_h = h / 15

        if relative in white_offsets:
            index = white_offsets.index(relative)
            x = self.cfg["x"] + w * self.cfg["white_ratio"]
            y = self.cfg["y"] + h - (index + 0.5) * white_h
        elif 1 <= relative <= 23 and note % 12 in BLACK_KEYS:
            previous_white_offset = max(v for v in white_offsets if v < relative)
            index = white_offsets.index(previous_white_offset)
            x = self.cfg["x"] + w * self.cfg["black_ratio"]
            y = self.cfg["y"] + h - (index + 1) * white_h
        else:
            return None

        return int(x), int(y)

    def click_note(self, note):

        pos = self.note_position(note)

        if pos is None:
            return

        x, y = pos

        mouse.position = (x, y)
        mouse.click(Button.left, 1)

    def test_note(self, note):

        if self.playing:
            return

        self.overlay.withdraw()

        self.status.config(
            text=f"Testing {note_name(note)}..."
        )

        def do_test():
            time.sleep(0.3)
            self.click_note(note)
            self.root.after(
                0,
                lambda: self.status.config(
                    text=f"Tested {note_name(note)}"
                )
            )

        threading.Thread(
            target=do_test,
            daemon=True
        ).start()

    # =====================
    # MIDI loading
    # =====================

    @staticmethod
    def build_tempo_map(midi):
        """Return (absolute_tick, tempo, cumulative_seconds) entries."""
        merged = mido.merge_tracks(midi.tracks)
        tempo = 500000  # MIDI default: 120 BPM
        absolute_tick = 0
        elapsed = 0.0
        tempo_map = [(0, tempo, 0.0)]

        for msg in merged:
            absolute_tick += msg.time
            if msg.type == "set_tempo":
                elapsed += mido.tick2second(
                    absolute_tick - tempo_map[-1][0],
                    midi.ticks_per_beat,
                    tempo_map[-1][1]
                )
                tempo = msg.tempo
                tempo_map.append((absolute_tick, tempo, elapsed))

        return tempo_map

    @staticmethod
    def ticks_to_seconds(tick, tempo_map, ticks_per_beat):
        """Convert an absolute MIDI tick position using the global tempo map."""
        entry = tempo_map[0]
        for candidate in tempo_map[1:]:
            if candidate[0] > tick:
                break
            entry = candidate
        start_tick, tempo, start_seconds = entry
        return start_seconds + mido.tick2second(
            tick - start_tick, ticks_per_beat, tempo
        )

    def clear_track_checkboxes(self):
        for widget in self.track_list_frame.winfo_children():
            widget.destroy()
        self.track_vars.clear()
        self.track_labels.clear()

    def select_all_tracks(self):
        for var in self.track_vars:
            var.set(True)

    def select_no_tracks(self):
        for var in self.track_vars:
            var.set(False)

    def get_selected_events(self):
        selected = []
        for track_events, var in zip(self.track_events, self.track_vars):
            if var.get():
                selected.extend(track_events)
        selected.sort(key=lambda event: event[0])
        return selected

    def load_midi(self):

        path = filedialog.askopenfilename(
            filetypes=[
                ("MIDI files", "*.mid *.midi"),
                ("All files", "*.*")
            ]
        )

        if not path:
            return

        try:
            midi = mido.MidiFile(path)
            tempo_map = self.build_tempo_map(midi)
            loaded_tracks = []
            max_duration = 0.0

            for track_index, track in enumerate(midi.tracks):
                absolute_tick = 0
                events = []
                track_name = ""

                for msg in track:
                    absolute_tick += msg.time
                    if msg.type == "track_name" and msg.name.strip():
                        track_name = msg.name.strip()
                    elif (
                        msg.type == "note_on"
                        and msg.velocity > 0
                        and 0 <= msg.note <= 127
                    ):
                        event_time = self.ticks_to_seconds(
                            absolute_tick, tempo_map, midi.ticks_per_beat
                        )
                        events.append((event_time, msg.note))
                        max_duration = max(max_duration, event_time)

                track_end_seconds = self.ticks_to_seconds(
                    absolute_tick, tempo_map, midi.ticks_per_beat
                )
                max_duration = max(max_duration, track_end_seconds)

                # Only show tracks that actually contain playable notes.
                if events:
                    events.sort(key=lambda event: event[0])
                    display_name = track_name or f"Track {track_index + 1}"
                    loaded_tracks.append((display_name, events))

            if not loaded_tracks:
                messagebox.showwarning(
                    "No notes", "No MIDI note events were found."
                )
                return

            self.midi_name = Path(path).name
            self.track_events = [events for _, events in loaded_tracks]
            self.midi_events = [
                event for events in self.track_events for event in events
            ]
            self.midi_events.sort(key=lambda event: event[0])
            self.midi_duration = max_duration

            self.clear_track_checkboxes()
            for index, (track_name, events) in enumerate(loaded_tracks):
                var = tk.BooleanVar(value=True)  # Keep old behaviour: all tracks on
                self.track_vars.append(var)
                label = f"{index + 1}. {track_name}  ({len(events)} notes)"
                self.track_labels.append(label)
                ttk.Checkbutton(
                    self.track_list_frame,
                    text=label,
                    variable=var
                ).pack(anchor="w", padx=6, pady=1)

            self.file_label.config(text=self.midi_name)
            self.seek_scale.configure(from_=0, to=max(self.midi_duration, 0.01), state="normal")
            self.update_seek_ui(0.0)
            self.status.config(
                text=f"Loaded {len(loaded_tracks)} tracks / {len(self.midi_events)} notes"
            )

        except Exception as e:
            messagebox.showerror("MIDI Error", str(e))

    # =====================
    # Playback
    # =====================

    def play(self):

        if self.playing:
            return

        if not self.track_events:
            messagebox.showwarning(
                "No MIDI",
                "Please import a MIDI file first."
            )
            return

        selected_events = self.get_selected_events()
        if not selected_events:
            messagebox.showwarning(
                "No tracks selected",
                "Please select at least one MIDI track."
            )
            return

        shift = self.transpose.get()
        # MIDI note numbers must remain in the valid 0..127 range.
        self.play_events = [
            (event_time, note + shift)
            for event_time, note in selected_events
            if 0 <= note + shift <= 127
        ]
        self.play_events.sort(key=lambda event: event[0])

        if not self.play_events:
            messagebox.showwarning(
                "No playable notes",
                "The selected transpose moves every selected note outside MIDI's 0–127 range."
            )
            return

        self.play_event_times = [event[0] for event in self.play_events]
        self.stop_event.clear()
        with self.seek_lock:
            self.seek_request = None
        self.playing = True

        self.overlay.withdraw()

        self.status.config(text="Playing...")
        self.update_seek_ui(self.position_seconds)

        threading.Thread(
            target=self.play_worker,
            daemon=True
        ).start()

    def play_worker(self):

        speed = float(self.speed.get())
        start_offset = max(0.0, min(self.position_seconds, self.midi_duration))
        start_time = time.monotonic() - start_offset / speed
        index = bisect_left(self.play_event_times, start_offset)
        last_ui_update = 0.0

        try:
            while index < len(self.play_events):

                if self.stop_event.is_set():
                    break

                # Apply a seek request made while playback is running.
                with self.seek_lock:
                    requested_seek = self.seek_request
                    self.seek_request = None

                if requested_seek is not None:
                    start_offset = max(0.0, min(requested_seek, self.midi_duration))
                    index = bisect_left(self.play_event_times, start_offset)
                    start_time = time.monotonic() - start_offset / speed
                    self.root.after(0, self.update_seek_ui, start_offset)
                    if index >= len(self.play_events):
                        break

                event_time, note = self.play_events[index]
                target_time = start_time + event_time / speed

                # Wait in short intervals so STOP and seek remain responsive.
                while not self.stop_event.is_set():
                    with self.seek_lock:
                        pending_seek = self.seek_request
                    if pending_seek is not None:
                        break

                    now = time.monotonic()
                    remaining = target_time - now
                    if remaining <= 0:
                        break

                    if now - last_ui_update >= 0.08:
                        current_position = max(0.0, min((now - start_time) * speed, self.midi_duration))
                        self.root.after(0, self.update_seek_ui, current_position)
                        last_ui_update = now

                    self.stop_event.wait(min(remaining, 0.01))

                if self.stop_event.is_set():
                    break

                # If the user dragged the slider during the wait, restart at that position.
                with self.seek_lock:
                    pending_seek = self.seek_request
                if pending_seek is not None:
                    continue

                if not self.ensure_note_in_range(note):
                    break

                self.click_note(note)
                index += 1

            completed = (
                not self.stop_event.is_set()
                and index >= len(self.play_events)
            )
            if completed:
                self.root.after(0, self.update_seek_ui, self.midi_duration)

        except Exception as e:

            self.root.after(
                0,
                lambda err=e:
                messagebox.showerror("Playback Error", str(err))
            )

        finally:

            self.playing = False

            self.root.after(
                0,
                self.playback_finished
            )

    def playback_finished(self):

        if self.stop_event.is_set():
            self.status.config(text="Stopped")
        else:
            self.status.config(text="Finished")

    def stop(self):

        if self.playing:
            self.stop_event.set()
            self.status.config(text="Stopping...")

    def emergency_stop(self):
        # Called by pynput's global keyboard listener thread.
        # Only signal the worker here; Tkinter UI updates happen in the main thread.
        self.stop_event.set()


# =========================
# Start
# =========================

if __name__ == "__main__":

    root = tk.Tk()

    print("load_midi exists:", hasattr(PianoPlayer, "load_midi"))
    print("PianoPlayer methods:", [
        name for name in dir(PianoPlayer)
        if not name.startswith("__")
    ])

    app = PianoPlayer(root)

    def on_close():
        app.stop()
        app.hotkey_listener.stop()
        save_config(app.cfg)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    root.mainloop()
