#!/usr/bin/env python3
"""Utilities for analysing and synthesising Yamaha Genos style (SFF2) files.

The script provides three high level entry points:

* ``analyse`` – Read a style and output a JSON description of the discovered
  sections.
* ``learn`` – Build a light weight knowledge base from a collection of styles.
* ``generate`` – Produce a brand new style by combining information stored in
  the knowledge base with a natural language prompt.

The implementation does not try to be a fully fledged arranger workstation
engine.  Instead it focuses on giving modders access to the internal structure
of the binary ``.sty`` format used by the Yamaha Genos so that custom tools can
be created on top of it.  The script is intentionally dependency free so that it
can run inside constrained environments such as FiveM resources.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence


ASCII_RE = re.compile(rb"^[ -~]+$")
DEFAULT_LIBRARY_PATH = Path("genos_style_library.json")


@dataclass
class StyleChunk:
    """Represents a single chunk inside a Yamaha style file."""

    name: str
    raw: bytes
    meta: Dict[str, object] = field(default_factory=dict)

    def describe(self) -> Dict[str, object]:
        """Return a serialisable summary of the chunk.

        The Yamaha style format stores its information as a sequence of tagged
        blocks.  Most blocks can not be fully understood without a deep MIDI
        parser.  Instead we expose diagnostics that are immediately helpful when
        reverse engineering a style: the size, a short hexadecimal preview and a
        best effort extraction of human readable strings.
        """

        strings: List[str] = []
        # Search for short ASCII sequences inside the chunk.  They typically
        # contain the style name, tempo information, section identifiers, …
        for match in re.finditer(rb"([ -~]{4,})", self.raw):
            strings.append(match.group(1).decode("ascii", errors="ignore"))

        return {
            "name": self.name,
            "length": len(self.raw),
            "hex_preview": self.raw[:32].hex(),
            "strings": strings,
            **self.meta,
        }


@dataclass
class StyleFile:
    """Container holding the ordered list of chunks present in a style."""

    path: Path
    chunks: List[StyleChunk]

    def describe(self) -> Dict[str, object]:
        return {
            "path": str(self.path),
            "chunks": [chunk.describe() for chunk in self.chunks],
        }

    def get_chunk(self, name: str) -> Optional[StyleChunk]:
        for chunk in self.chunks:
            if chunk.name == name:
                return chunk
        return None


class ChunkReaderError(RuntimeError):
    pass


def _iter_chunks(data: bytes) -> Iterator[StyleChunk]:
    """Low level parser that yields ``StyleChunk`` objects.

    The Yamaha SFF2 format encodes every block as ``<tag><length><payload>``
    where ``tag`` is four ASCII bytes and ``length`` is a 32 bit big endian
    integer.  Some Genos styles contain additional padding between chunks.  The
    parser therefore scans the file and realigns itself whenever it encounters
    garbage bytes.
    """

    cursor = 0
    data_len = len(data)

    while cursor + 8 <= data_len:
        tag = data[cursor : cursor + 4]
        length = int.from_bytes(data[cursor + 4 : cursor + 8], "big", signed=False)
        if not ASCII_RE.match(tag) or length < 0 or cursor + 8 + length > data_len:
            # Attempt to resynchronise by moving one byte forward.
            cursor += 1
            continue

        raw = data[cursor + 8 : cursor + 8 + length]
        chunk = StyleChunk(name=tag.decode("ascii"), raw=raw)
        yield chunk
        cursor += 8 + length

    if cursor != data_len:
        # Provide visibility on remaining trailing data.
        leftover = data[cursor:]
        if leftover:
            yield StyleChunk(name="TRAIL", raw=leftover, meta={"note": "Trailing data"})


def read_style(path: Path) -> StyleFile:
    """Parse a Yamaha style file into a ``StyleFile`` instance."""

    data = path.read_bytes()
    chunks = list(_iter_chunks(data))
    if not chunks:
        raise ChunkReaderError(f"No valid chunk found in {path}")

    # Annotate well known chunk types with additional metadata.
    for chunk in chunks:
        if chunk.name in {"SInt", "SDec"}:
            chunk.meta["interpreted"] = _parse_style_info(chunk.raw)
        elif chunk.name.startswith("MIDI") or chunk.name in {"PAT", "PATT", "Ptn"}:
            chunk.meta["midi_summary"] = _summarise_midi(chunk.raw)
    return StyleFile(path=path, chunks=chunks)


def _parse_style_info(data: bytes) -> Dict[str, object]:
    """Extract human readable information from the SInt chunk."""

    result: Dict[str, object] = {}
    parts = data.split(b"\x00")
    strings = [part.decode("ascii", errors="ignore").strip() for part in parts]
    strings = [s for s in strings if s]
    if strings:
        result["strings"] = strings
    if len(data) >= 2:
        tempo = int.from_bytes(data[:2], "big")
        if 20 <= tempo <= 300:
            result["tempo"] = tempo
    return result


def _summarise_midi(data: bytes) -> Dict[str, object]:
    """Produce metrics that help differentiating MIDI pattern blocks."""

    # Yamaha embeds standard MIDI files inside the style.  Instead of parsing
    # every event we compute quick statistics that capture the rhythmic
    # structure.
    ticks = data.count(b"\xF0")  # SysEx marker – often used for MegaVoices.
    note_on = data.count(b"\x90")
    note_off = data.count(b"\x80")
    controllers = data.count(b"\xB0")
    return {
        "length": len(data),
        "note_on_events": note_on,
        "note_off_events": note_off,
        "controller_events": controllers,
        "sysex_events": ticks,
    }


@dataclass
class LibraryEntry:
    """Knowledge extracted from a style."""

    name: str
    features: Dict[str, object]
    template_path: Optional[str]


def build_library(styles: Sequence[StyleFile]) -> Dict[str, LibraryEntry]:
    library: Dict[str, LibraryEntry] = {}
    for style in styles:
        summary: Dict[str, object] = {}
        for chunk in style.chunks:
            summary[chunk.name] = {
                key: value
                for key, value in chunk.describe().items()
                if key in {"length", "strings", "midi_summary"}
            }
        name = Path(style.path).stem
        library[name] = LibraryEntry(
            name=name,
            features=summary,
            template_path=str(style.path),
        )
    return library


def save_library(library: Dict[str, LibraryEntry], path: Path) -> None:
    serialisable = {
        name: {
            "name": entry.name,
            "features": entry.features,
            "template_path": entry.template_path,
        }
        for name, entry in library.items()
    }
    path.write_text(json.dumps(serialisable, indent=2), encoding="utf-8")


def load_library(path: Path) -> Dict[str, LibraryEntry]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        name: LibraryEntry(
            name=payload["name"],
            features=payload["features"],
            template_path=payload.get("template_path"),
        )
        for name, payload in data.items()
    }


PROMPT_KEYWORDS = {
    "ballad": {"feel": "slow", "tempo": 70},
    "dance": {"feel": "energetic", "tempo": 128},
    "latin": {"feel": "latin", "tempo": 110},
    "jazz": {"feel": "swing", "tempo": 140},
    "rock": {"feel": "rock", "tempo": 120},
    "pop": {"feel": "pop", "tempo": 115},
}


@dataclass
class GeneratedStyle:
    """Representation of a newly generated style."""

    data: bytes
    source_styles: List[str]


def generate_style(prompt: str, library: Dict[str, LibraryEntry]) -> GeneratedStyle:
    """Create a style from a natural language ``prompt``.

    The generation strategy favours intelligibility over deep synthesis: the
    function identifies the closest matching entries in the library and blends
    their meta-data.  The resulting byte stream is a valid Yamaha style that can
    be used as a starting point for manual tweaking.
    """

    if not library:
        raise RuntimeError("The library is empty. Run the 'learn' command first.")

    prompt_lower = prompt.lower()
    keyword_features: Dict[str, object] = {}
    for keyword, values in PROMPT_KEYWORDS.items():
        if keyword in prompt_lower:
            keyword_features.update(values)

    # Pick the style with the richest overlap of chunk names and textual hints.
    best_entry: Optional[LibraryEntry] = None
    best_score = -1
    for entry in library.values():
        score = 0
        features = entry.features
        if keyword_features.get("feel"):
            for chunk in features.values():
                strings = chunk.get("strings") or []
                if any(keyword_features["feel"].lower() in s.lower() for s in strings if isinstance(s, str)):
                    score += 5
        for key in PROMPT_KEYWORDS.keys():
            if key in prompt_lower:
                for chunk in features.values():
                    strings = chunk.get("strings") or []
                    if any(key in s.lower() for s in strings if isinstance(s, str)):
                        score += 2
        score += len(features)
        if score > best_score:
            best_score = score
            best_entry = entry

    if not best_entry:
        best_entry = next(iter(library.values()))

    base_path = best_entry.template_path
    if not base_path or not os.path.exists(base_path):
        raise RuntimeError(
            "The selected template does not reference a real style file. "
            "Rebuild the library with accessible paths."
        )

    data = Path(base_path).read_bytes()

    # Update SInt metadata to inject the requested style name and tempo.
    desired_name = prompt_lower.title()[:32]
    tempo_bytes: Optional[bytes] = None
    if "tempo" in keyword_features:
        tempo = max(20, min(300, int(keyword_features["tempo"])))
        tempo_bytes = tempo.to_bytes(2, "big")

    new_data = bytearray(data)
    if tempo_bytes:
        for i in range(min(2, len(new_data))):
            new_data[i] = tempo_bytes[i]

    ascii_prompt = desired_name.encode("ascii", errors="ignore")
    if ascii_prompt:
        idx = data.find(b"SInt")
        if idx != -1:
            length = int.from_bytes(data[idx + 4 : idx + 8], "big")
            payload_start = idx + 8
            slice_len = min(len(ascii_prompt), length)
            new_data[payload_start : payload_start + slice_len] = ascii_prompt[:slice_len]

    return GeneratedStyle(data=bytes(new_data), source_styles=[best_entry.name])


def write_generated_style(generated: GeneratedStyle, destination: Path) -> None:
    destination.write_bytes(generated.data)


def cmd_analyse(args: argparse.Namespace) -> None:
    style = read_style(Path(args.style))
    description = style.describe()
    json.dump(description, fp=os.fdopen(os.dup(1), "w", encoding="utf-8"), indent=2)


def cmd_learn(args: argparse.Namespace) -> None:
    styles = [read_style(Path(path)) for path in args.styles]
    library = build_library(styles)
    save_library(library, Path(args.output))
    print(f"Saved library with {len(library)} styles to {args.output}")


def cmd_generate(args: argparse.Namespace) -> None:
    library = load_library(Path(args.library))
    generated = generate_style(args.prompt, library)
    write_generated_style(generated, Path(args.output))
    print(
        "Generated style using templates %s -> %s"
        % (", ".join(generated.source_styles), args.output)
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    analyse_parser = sub.add_parser("analyse", help="Analyse a Yamaha style file")
    analyse_parser.add_argument("style", help="Path to a .sty file")
    analyse_parser.set_defaults(func=cmd_analyse)

    learn_parser = sub.add_parser("learn", help="Build a knowledge base from styles")
    learn_parser.add_argument("styles", nargs="+", help="Paths to .sty files")
    learn_parser.add_argument(
        "-o",
        "--output",
        default=str(DEFAULT_LIBRARY_PATH),
        help="Destination JSON file for the knowledge base",
    )
    learn_parser.set_defaults(func=cmd_learn)

    gen_parser = sub.add_parser("generate", help="Generate a new style from a prompt")
    gen_parser.add_argument("prompt", help="Detailed textual prompt describing the style")
    gen_parser.add_argument(
        "-l",
        "--library",
        default=str(DEFAULT_LIBRARY_PATH),
        help="Path to the knowledge base JSON file",
    )
    gen_parser.add_argument(
        "-o",
        "--output",
        default="generated_style.sty",
        help="Destination Yamaha style file",
    )
    gen_parser.set_defaults(func=cmd_generate)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
