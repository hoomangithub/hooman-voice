"""Extract and prepare only files from the pinned native archives."""

import argparse
import re
import shutil
import stat
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile


def remove_once(source: str, pattern: str) -> str:
    result, count = re.subn(pattern, "", source, flags=re.MULTILINE | re.DOTALL)
    if count != 1:
        raise ValueError("The pinned whisper server UI source did not match its expected form.")
    return result


def disable_whisper_web_ui(root: Path) -> None:
    server = root / "examples" / "server" / "server.cpp"
    source = server.read_text(encoding="utf-8")
    source = remove_once(source, r'^    std::string const default_content = R"\(\n.*?^    \)";\n\n')
    source = remove_once(source, r'^    // this is only called if no index\.html is found in the public --path\n'
                         r'    svr->Get\(sparams\.request_path \+ "/", .*?^    \}\);\n\n')
    source = remove_once(source, r'^    // Set the base directory for serving static files\n'
                         r'    svr->set_base_dir\(sparams\.public_path\);\n\n')
    source = remove_once(source, r'^    std::string public_path +=.*?\n')
    source = remove_once(source, r'^    fprintf\(stderr, "  --public PATH,.*?\n')
    source = remove_once(source, r'^        else if \( +arg == "--public"\).*?\n')
    server.write_text(source, encoding="utf-8", newline="\n")


def extract(archive: Path, destination: Path, whisper_root: str | None) -> None:
    with ZipFile(archive) as package:
        files = []
        seen = set()
        for entry in package.infolist():
            parts = entry.orig_filename.removesuffix("/").split("/")
            if (any(not part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                    or re.search(r'[<>:"\\|?*\x00-\x1f]', part) for part in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError(f"Unsafe path in {archive.name}: {entry.orig_filename!r}")
            if whisper_root is not None:
                if parts[0] != whisper_root:
                    raise ValueError(f"Unexpected root in {archive.name}: {parts[0]!r}")
                parts = parts[1:]
            if entry.is_dir():
                continue
            if whisper_root is None:
                # The server loads backend DLLs dynamically; keep all its CPU variants.
                if not (parts[-1].lower().endswith(".dll") or parts[-1].lower() == "llama-server.exe"
                        or parts[-1].upper().startswith("LICENSE")):
                    continue
                parts = parts[-1:]
            if not parts:
                raise ValueError(f"Missing file name in {archive.name}: {entry.orig_filename!r}")
            key = "/".join(parts).casefold()
            if key in seen:
                raise ValueError(f"Duplicate file in {archive.name}: {entry.orig_filename!r}")
            seen.add(key)
            files.append((entry, destination.joinpath(*parts)))
        if whisper_root is None and "llama-server.exe" not in seen:
            raise ValueError(f"llama-server.exe not found in {archive.name}.")
        destination.mkdir(parents=True)
        for entry, path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            with package.open(entry) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
    if whisper_root is not None:
        disable_whisper_web_ui(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--whisper-root")
    args = parser.parse_args()
    extract(args.archive, args.destination, args.whisper_root)


if __name__ == "__main__":
    main()
