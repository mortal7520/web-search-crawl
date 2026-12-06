package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

const versionJSON = `{"version":"4.0.0","cli":"wsc-go"}`

func appRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_APP_ROOT")); v != "" {
		return v
	}
	return `D:\Apps\WebSearchCrawl`
}

func srcRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_SRC_ROOT")); v != "" {
		return v
	}
	return `D:\workspace\web-search-crawl`
}

func main() {
	if len(os.Args) < 2 || os.Args[1] == "-h" || os.Args[1] == "--help" || os.Args[1] == "help" {
		fmt.Print(`wsc — WebSearchCrawl v4.0 Native Go Thin CLI (OSS-first orchestrator)

Usage:
  wsc --version                      Instant native version JSON
  wsc fetch <url> [--engine E]       auto|http|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox
  wsc map <domain> [--query Q]       Crawl4AI AsyncUrlSeeder (sitemap+cc + BM25, 0 browser)
  wsc batch <url...> [--engine E]    Crawl4AI MemoryAdaptiveDispatcher / Scrapling AsyncStealthySession pool
  wsc apis <url>                     Scrapling StealthySession(record_requests=True) Shadow API discovery
  wsc site <url> [--depth N]         Crawl4AI deep crawl (FilterChain + BM25ContentFilter + CacheMode)
  wsc search <query> [--platform P]  ddgs + openserp + mcporter + opencli + rensa + Qwen3 rerank
  wsc doc <path_or_url> [--deep]     pdf_oxide (Rust) / isolated IBM Docling / markitdown / yt-dlp
  wsc extract <url> --css JSON       Scrapling adaptive CSS extractor
  wsc memory <search|ingest|stats|optimize>  LanceDB native hybrid RRFReranker + BTree + RTX Qwen3
  wsc watch <add|list|check> [url]   Zero-token hishel/SQLite change monitor (new|same|changed)
  wsc vision <img.png> <target>      CuaDriver live UIA + local RTX Qwen3-VL loopback
  wsc warc <file.warc.gz>            Official warcio ISO 28500 replay
  wsc modules | doctor | audit       Declarative OSS modules, GPU status, official Rust tach + SPDX gate
`)
		return
	}
	if os.Args[1] == "-v" || os.Args[1] == "--version" || os.Args[1] == "version" {
		fmt.Println(versionJSON)
		return
	}
	py := filepath.Join(appRoot(), "venv", "Scripts", "python.exe")
	args := append([]string{"-m", "wsc.cli"}, os.Args[1:]...)
	cmd := exec.Command(py, args...)
	cmd.Dir = srcRoot()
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
