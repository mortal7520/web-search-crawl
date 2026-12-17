"""Opt-in, local Windows OCR. Return candidate rectangles, never a verified quotation."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from wsc.kernel.config import run_cmd
from wsc.kernel.net_guard import scrub_credentials

# Static script. The file path and page selector travel as JSON over stdin.
# The search phrase stays in Python. No file content is evaluated as a command.
_RECOGNIZE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$methods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1
}
$async = $methods | Where-Object {$_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'}
function Read-Operation($op, [type]$type) {
    $async.MakeGenericMethod($type).Invoke($null,@($op)).GetAwaiter().GetResult()
}
$argsIn = [Console]::In.ReadToEnd() | ConvertFrom-Json
$fileType = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$decoderType = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$bitmapType = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$engine = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]::TryCreateFromUserProfileLanguages()
if (!$engine) {throw 'no_recognizer'}
$file = Read-Operation ($fileType::GetFileFromPathAsync($argsIn.path)) $fileType
$count = 1
if ($argsIn.pdf) {
    $pdfType = [Windows.Data.Pdf.PdfDocument,Windows.Data.Pdf,ContentType=WindowsRuntime]
    $pdf = Read-Operation ($pdfType::LoadFromFileAsync($file)) $pdfType
    $count = $pdf.PageCount
}
$pages = @()
$first = 1
$last = [Math]::Min([int]$count, 8)
if ($argsIn.page) {$first = $last = [int]$argsIn.page}
for ($i = $first; $i -le $last -and $i -le $count; $i++) {
    if ($argsIn.pdf) {
        $sheet = $pdf.GetPage($i-1)
        $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]::new()
        $opt = [Windows.Data.Pdf.PdfPageRenderOptions,Windows.Data.Pdf,ContentType=WindowsRuntime]::new()
        $scale = [Math]::Min(2.0, 2600.0 / [Math]::Max($sheet.Size.Width,$sheet.Size.Height))
        $opt.DestinationWidth = [uint32]($sheet.Size.Width * $scale)
        $opt.DestinationHeight = [uint32]($sheet.Size.Height * $scale)
        if (!$opt.DestinationWidth -or !$opt.DestinationHeight) {throw 'invalid_dimensions'}
        $action = $methods | Where-Object {$_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'}
        $action.Invoke($null,@($sheet.RenderToStreamAsync($stream,$opt))).Wait()
        $sheet.Dispose()
        $stream.Seek(0)
    } else {
        $stream = Read-Operation ($file.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType,Windows.Storage.Streams,ContentType=WindowsRuntime])
    }
    $decoder = Read-Operation ($decoderType::CreateAsync($stream)) $decoderType
    if ($decoder.PixelWidth * [long]$decoder.PixelHeight -gt 16000000) {throw 'image_too_large'}
    $bitmap = Read-Operation ($decoder.GetSoftwareBitmapAsync()) $bitmapType
    $result = Read-Operation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime])
    $lines = foreach ($line in $result.Lines) {
        $words = foreach ($word in $line.Words) {
            $box = $word.BoundingRect
            @{text=$word.Text; x=$box.X; y=$box.Y; w=$box.Width; h=$box.Height}
        }
        @{words=@($words)}
    }
    $pages += @{number=$i; width=$bitmap.PixelWidth; height=$bitmap.PixelHeight; lines=@($lines)}
    $bitmap.Dispose()
    $stream.Dispose()
}
@{pages=$pages; count=$count; language=$engine.RecognizerLanguage.LanguageTag} | ConvertTo-Json -Depth 8 -Compress
"""


def recognize(path: Path, page):
    if os.name != "nt":
        return {"error": "windows_ocr_unavailable"}
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    payload = dict(path=str(path), page=page, pdf=path.suffix.lower() == ".pdf")
    code, raw, _ = run_cmd([str(exe), "-NoProfile", "-NonInteractive", "-Command", _RECOGNIZE],
                           timeout=45, max_stdout=4*1024*1024, stdin_bytes=json.dumps(payload).encode())
    if code:
        return {"error": "windows_ocr_failed"}
    return json.loads(raw)


def locate(data, phrase, page=None, column="full"):
    """Locate on one OCR line at a time. Coordinates refer to the displayed raster."""
    if "error" in data:
        return {"ok": False, **data}
    total = data["count"]
    if page and page > total:
        return {"ok": False, "error": "page_out_of_range", "total_pages": total}
    expected = [page] if page else list(range(1, min(total, 8) + 1))
    if not expected or [p["number"] for p in data["pages"]] != expected:
        return {"ok": False, "error": "incomplete_ocr_response"}
    pattern = re.compile(r"\s+".join(re.escape(s) for s in phrase.split()))
    hits, empty, snippets = [], [], []
    clipped = False
    for sheet in data["pages"]:
        number, width, height = sheet["number"], sheet["width"], sheet["height"]
        if not any(line["words"] for line in sheet["lines"]):
            empty.append(number)
        for line in sheet["lines"]:
            words = line["words"]
            text = ""
            spans = []
            for word in words:
                token = word["text"]
                if not token:
                    continue
                if text and not re.search(r"[\u3400-\u9fff]", text[-1] + token[0]):
                    text += " "
                spans.append((len(text), len(text) + len(token), word))
                text += token
            for match in pattern.finditer(text):
                boxes = [w for a, b, w in spans if b > match.start() and a < match.end()]
                x, y = min(w["x"] for w in boxes), min(w["y"] for w in boxes)
                right = max(w["x"] + w["w"] for w in boxes)
                bottom = max(w["y"] + w["h"] for w in boxes)
                if column == "left" and right > width/2 or column == "right" and x < width/2:
                    continue
                if len(hits) >= 8:
                    clipped = True
                    break
                hits.append(dict(page=number, column=column, box=[x, y, right, bottom],
                                 raster=[width, height], basis="ocr_candidate"))
                snippet = scrub_credentials(text)[max(0, match.start()-48):match.end()+48]
                snippets.append(f"OCR 候选 · 第 {number} 页 · 像素框 ({x}, {y})–({right}, {bottom})\n{snippet}")
    result = dict(ok=bool(hits), engine="windows_ocr", language=data["language"], matches=hits,
                  total_pages=total, processed_pages=len(expected), empty_pages=empty, verified=False,
                  truncated=clipped or (page is None and total > len(expected)), markdown="\n\n".join(snippets))
    result["chars"] = len(result["markdown"])
    if not hits:
        result["error"] = "no_ocr_text" if len(empty) == len(expected) else "no_match_in_ocr"
    return result


def scan_file(path, phrase, page, column):
    if not phrase or not phrase.strip() or len(phrase) > 256 or column not in {"full", "left", "right"}:
        return {"ok": False, "error": "invalid_scan_lookup"}
    if page is not None and not 1 <= page <= 2147483647:
        return {"ok": False, "error": "page_out_of_range"}
    try:
        if path.stat().st_size > 64*1024*1024:
            return {"ok": False, "error": "scan_too_large"}
        return locate(recognize(path, page), phrase, page, column)
    except (OSError, ValueError, TimeoutError, TypeError, KeyError):
        return {"ok": False, "error": "scan_unavailable"}
