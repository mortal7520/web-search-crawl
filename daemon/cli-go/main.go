package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
)

const versionJSON = `{"version":"4.2.0","cli":"wsc-go"}`

func appRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_APP_ROOT")); v != "" {
		return v
	}
	if runtime.GOOS == "windows" {
		return `D:\Apps\WebSearchCrawl`
	}
	if _, err := os.Stat("/mnt/d/Apps/WebSearchCrawl"); err == nil {
		return "/mnt/d/Apps/WebSearchCrawl"
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "share", "web-search-crawl")
}

func srcRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_SRC_ROOT")); v != "" {
		return v
	}
	if runtime.GOOS == "windows" {
		return `D:\workspace\web-search-crawl`
	}
	if _, err := os.Stat("/mnt/d/workspace/web-search-crawl"); err == nil {
		return "/mnt/d/workspace/web-search-crawl"
	}
	if wd, err := os.Getwd(); err == nil {
		return wd
	}
	return "."
}

func resolvePython() string {
	if runtime.GOOS == "windows" {
		cand := filepath.Join(appRoot(), "venv", "Scripts", "python.exe")
		if _, err := os.Stat(cand); err == nil {
			return cand
		}
		return "python.exe"
	}
	cand := filepath.Join(appRoot(), "venv", "bin", "python")
	if _, err := os.Stat(cand); err == nil {
		return cand
	}
	return "python3"
}

func withPythonPath(env []string, root string) []string {
	sep := string(os.PathListSeparator)
	out := make([]string, 0, len(env)+1)
	found := false
	for _, kv := range env {
		if strings.HasPrefix(strings.ToUpper(kv), "PYTHONPATH=") {
			idx := strings.IndexByte(kv, '=')
			cur := kv[idx+1:]
			if cur == "" {
				out = append(out, "PYTHONPATH="+root)
			} else {
				out = append(out, "PYTHONPATH="+root+sep+cur)
			}
			found = true
		} else {
			out = append(out, kv)
		}
	}
	if !found {
		out = append(out, "PYTHONPATH="+root)
	}
	return out
}

func main() {
	if len(os.Args) < 2 || os.Args[1] == "-h" || os.Args[1] == "--help" || os.Args[1] == "help" {
		fmt.Print(`wsc — WebSearchCrawl v4.2 Native Go Thin CLI (6-layer OSS-first orchestrator)

Usage:
  wsc --version                      Instant native version JSON (4.2.0)
  wsc fetch|read <url> [--engine E]  auto|http|wreq|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox
  wsc map <domain> [--query Q]       Crawl4AI AsyncUrlSeeder (sitemap+cc + BM25, 0 browser)
  wsc batch <url...> [--engine E]    Crawl4AI MemoryAdaptiveDispatcher / Scrapling AsyncStealthySession pool
  wsc apis <url> [--replay]          Shadow XHR/JSON API discovery & $0 HTTP replay
  wsc site <url> [--depth N]         Crawl4AI deep crawl (FilterChain + BM25ContentFilter + CacheMode)
  wsc search [platform] <query>      59-platform + Tier-0 .env + ddgs + openserp + mcporter + rensa + Qwen3 rerank
  wsc research <query> [--rounds N]  Multi-round iterative deep_loop research (schema_version=2)
  wsc doc <path_or_url> [--deep|--ocr] pdf_oxide (Rust) / RTX GPU OCR / isolated Docling / markitdown / yt-dlp
  wsc extract <url> --css JSON       Scrapling adaptive CSS extractor
  wsc memory <search|ingest|stats|optimize>  LanceDB native hybrid RRFReranker + BTree + RTX Qwen3
  wsc tree <file> <query>            PageIndex hierarchical TOC tree query
  wsc graph <add|query>              Embedded bi-temporal knowledge graph (SQLite WAL)
  wsc watch <add|list|check> [url]   Zero-token ETag/304 + single-truth archive diff
  wsc vision <img.png> <target>      CuaDriver live UIA + local RTX Qwen3-VL loopback
  wsc warc <file.warc.gz>            Official warcio ISO 28500 replay
  wsc platforms | modules | doctor | audit | bench
`)
		return
	}
	if os.Args[1] == "-v" || os.Args[1] == "--version" || os.Args[1] == "version" {
		fmt.Println(versionJSON)
		return
	}
	py := resolvePython()
	args := append([]string{"-m", "wsc.surfaces.cli"}, os.Args[1:]...)
	cmd := exec.Command(py, args...)
	// CRITICAL: preserve caller CWD so relative file paths (`wsc doc ./report.pdf`) resolve accurately!
	cmd.Env = withPythonPath(os.Environ(), srcRoot())
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		if ee, ok := err.(*exec.ExitError); ok {
			os.Exit(ee.ExitCode())
		}
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
