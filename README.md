# Hooman Voice

Lokales deutsches Diktat für Windows 10/11 x64. **Strg+Leertaste** startet und stoppt die Aufnahme. Hooman Voice erkennt Sprache, überarbeitet den Text und kopiert ihn als Unicode in die Zwischenablage. Wenn dasselbe sichere Eingabeziel noch aktiv ist, sendet die App zusätzlich Strg+V. Nach einem Zielwechsel bleibt der Text nur in der Zwischenablage. Scheitert die Überarbeitung oder erscheint sie unplausibel, wird nichts automatisch eingefügt. Das Original lässt sich manuell kopieren.

## Ersteinrichtung unter Windows 10/11 (x64)

**Wenn du ein fertiges Paket hast, nimm die gepackte App.** `Start.cmd` ist für den Start aus dem Quellcode; für die fertige App brauchst du weder Python noch Visual Studio oder das Vulkan SDK.

### A. Gepackte App starten

1. Entpacke das ZIP vollständig in einen beschreibbaren Ordner, zum Beispiel `%USERPROFILE%\Apps\HoomanVoice`. Starte die App nicht direkt aus dem ZIP. `HoomanVoice.exe`, `_internal` und `runtime` müssen im selben Ordner liegen.
2. Starte `HoomanVoice.exe` per Doppelklick, als normaler Benutzer.
3. Richte beim ersten Start die Modelle ein und teste das Mikrofon wie unten beschrieben.

### B. Aus dem Quellcode starten

1. Klone das Repository oder entpacke das Quellcode-ZIP in einen beschreibbaren Ordner. Öffne dort eine **x64-PowerShell** (im Ordner mit `Start.cmd`).
2. Installiere [uv](https://docs.astral.sh/uv/getting-started/installation/), öffne PowerShell danach neu und prüfe mit `uv --version`, ob der Befehl verfügbar ist. Python 3.12 musst du nicht separat installieren.
3. Installiere über den [Visual Studio Installer](https://visualstudio.microsoft.com/downloads/) **Visual Studio 2019 oder 2022 Build Tools** mit **Desktopentwicklung mit C++**, **MSVC-C++-x64/x86-Tools** und einem **Windows 10 oder 11 SDK**. Das Skript bevorzugt 2019, wenn beide Versionen installiert sind. Visual Studio 2026 allein ersetzt diese Build-Toolchain nicht.
4. Starte mit:

   ```powershell
   .\Start.cmd
   ```

   Beim ersten Start richtet das Skript `.venv` mit Python 3.12 ein, verwendet ein vorhandenes passendes Vulkan SDK oder installiert es projektlokal unter `.build\vulkan-sdk` und erstellt die nativen Laufzeiten unter `runtime`. Dafür sind Internetzugang und zusätzlicher freier Speicher nötig. Grafiktreiber werden nicht geändert. Bei späteren Starts nutzt das Skript die vorhandene Umgebung und Laufzeiten wieder.

   Wenn du die Einrichtung separat ausführen oder ihre Ausgaben in PowerShell sehen willst:

   ```powershell
   .\scripts\setup.ps1 -InstallLocalSdk
   ```

   Für ein bereits vorhandenes passendes x64-Vulkan-SDK kannst du stattdessen `-VulkanSdkPath` mit dessen Ordner angeben. Die erwartete Version steht in [`resources/runtimes.json`](resources/runtimes.json). Nach erfolgreichem Setup startest du die App mit `Start.cmd`.

### Modelle herunterladen und erstes Diktat testen

1. Klicke im Hauptfenster auf **Modelle herunterladen** und bestätige den einmaligen Download (zusammen ca. **3,4 GB**). Die Modelle landen in `stt-model`: bei der gepackten App neben der EXE, beim Start aus dem Quellcode im Projektordner. Warte, bis **Bereit** angezeigt wird. Danach funktioniert das Diktat offline.
2. Wenn kein Mikrofonpegel sichtbar ist, wähle das Eingabegerät in den **Einstellungen** von Hooman Voice. Prüfe in den Windows-Einstellungen unter **Mikrofon**, ob Desktop-Apps darauf zugreifen dürfen. Wenn das Laden auf der GPU scheitert, versuche in den App-Einstellungen **Nur CPU**.
3. Öffne den Windows-Editor, setze den Cursor ins Dokument, drücke **Strg+Leertaste**, sprich einen kurzen deutschen Satz und drücke **Strg+Leertaste** erneut. Bleibt dasselbe sichere Eingabeziel aktiv, fügt die App den Text dort ein. Andernfalls kannst du ihn mit **Strg+V** einfügen. Ist der Hotkey bereits belegt, ändere ihn in den App-Einstellungen oder verwende **Start/Stopp** im Hauptfenster.

Die App speichert keine Diktathistorie. Windows kann kopierten Text bei aktivierter Zwischenablagesynchronisierung selbst synchronisieren.

## Bedienen

Für die Aufnahme per Button kann Hooman Voice das zuletzt aktive externe Ziel merken. Die App wechselt den Fokus nicht zurück; zum Einfügen muss das sichere externe Ziel bei Abschluss wieder aktiv sein. Ein Klick auf **X** beendet Hooman Voice vollständig, genauso wie **Strg+Q** im Hauptfenster oder **Beenden** im Tray-Menü.

Im Hauptfenster startet **▶ Start** die Aufnahme. **■ Stopp** beendet sie beim Drücken der linken Maustaste. Danach gelieferte Audioblöcke werden nicht mehr übernommen. Die blaue Bestätigung **✓ Aufnahme gestoppt** erscheint sofort und verschwindet mit dem Ende der Verarbeitung. Während der Textverarbeitung zeigt der gelbe Knopf **Modell verarbeitet**. Anschließend ist **Start** wieder verfügbar.

Der Lautsprecher in der Windows-Taskleiste und im Infobereich ist **rot** während der Aufnahme und **gelb** während der Spracherkennung und Textüberarbeitung. Sonst ist er **grün**, auch direkt nach dem Stoppen und nach Abschluss der Verarbeitung.

Zeigt Windows bei einer angehefteten Verknüpfung ein festes Symbol, erkennst du den aktuellen Zustand am farbigen Punkt auf dem Taskleistensymbol. Nach einem Umzug des Ordners löse eine Verknüpfung zum alten Pfad und hefte die laufende App vom neuen Ort aus wieder an.

## Windows-Paket neu bauen (`dist\HoomanVoice`)

1. Richte zuerst das Projekt und die nativen Laufzeiten wie unter [Aus dem Quellcode starten](#b-aus-dem-quellcode-starten) ein. Beende eine laufende Hooman-Voice-Instanz vollständig.
2. Führe im Projektordner in PowerShell aus:

   ```powershell
   .\scripts\build-app.ps1
   ```

   Das Skript sucht nach offiziell weiterverteilbaren **x64-MSVC-CRT-DLLs ab Version 14.50**. Falls es meldet, dass `-MsvcRedistPath` fehlt, gib den CRT-Ordner explizit an. Wenn der lokale Referenzordner vorhanden ist, lautet der Befehl genau:

   ```powershell
   .\scripts\build-app.ps1 -MsvcRedistPath '.\.build\portable-reference\Microsoft.VC145.CRT'
   ```

   `.build` ist nicht Teil des Repositorys; **in einem frischen Checkout existiert dieser Ordner nicht**. Verwende dann einen offiziellen CRT-Ordner, beispielsweise aus einer lizenzierten [Visual Studio 2026- oder Build-Tools-Installation](https://learn.microsoft.com/en-us/visualstudio/releases/2026/redistribution). Der Pfad liegt dort typischerweise unter `VC\Redist\MSVC\<Version>\x64\Microsoft.VC145.CRT`. Gib den **Ordner** mit `msvcp140.dll`, `vcruntime140.dll` und `vcruntime140_1.dll` an, nicht die Datei `vc_redist.x64.exe` und nicht `System32`.

   ```powershell
   .\scripts\build-app.ps1 -MsvcRedistPath 'C:\Pfad\zu\x64\Microsoft.VC145.CRT'
   ```

3. Starte die neu gebaute Version:

   ```powershell
   .\dist\HoomanVoice\HoomanVoice.exe
   ```

Der Build ersetzt `HoomanVoice.exe`, `_internal` und `runtime`. **Lösche `dist` nicht vorher:** Ein vorhandener Ordner `dist\HoomanVoice\stt-model` bleibt beim Neuaufbau erhalten. Das Skript packt keine Modelle ein und kopiert sie nicht aus dem Projektordner. Gib den vollständigen Ordner `dist\HoomanVoice` weiter, nicht nur die EXE.

## Entwickeln und prüfen

```powershell
uv sync --frozen --python 3.12
uv run --frozen pytest -q
uv run --frozen pyright
uv run --frozen ruff check .
```

Mit gebauten Runtimes und eingerichteten Modellen:

```powershell
uv run --frozen python scripts/smoke_models.py --device auto
uv run --frozen python scripts/smoke_models.py --device cpu
uv run --frozen python scripts/smoke_windows.py
uv run --frozen python scripts/smoke_dpi.py .build/screenshots
```

Der Desktop-Smoke erzeugt eigene Notepad-Fenster und verändert die Zwischenablage. Er benötigt eine freie interaktive Sitzung und die deutsche TTS-Stimme Microsoft Hedda Desktop. Im temporären Testprofil verwendet er Strg+Leertaste oder bei Belegung Strg+F8. Er sendet den Hotkey nur, wenn die Testinstanz ihn registriert hat. `--microphone-only` prüft ausschließlich den Eingang. Die TTS-Smokes beurteilen nicht die Sprachqualität eines echten Mikrofondiktats.

Für den Offline-Smoke die Ausgabe in einen separaten Testpfad mit Leerzeichen kopieren, validierte Modelle daneben unter `stt-model` ablegen und `scripts/smoke-offline.ps1 -Action Enable -Executable '<Pfad zur EXE>'` mit administrativen Rechten ausführen. Danach als regulärer Benutzer `uv run --frozen python scripts/smoke_windows.py --exe '<Pfad zur EXE>'` ausführen. Abschließend dieselben Firewallregeln per `-Action Disable` entfernen.
