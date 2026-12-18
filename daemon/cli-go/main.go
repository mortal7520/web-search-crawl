package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

const (
	wscVersion            = "4.3.0"
	daemonProtocolVersion = 2
	versionJSON           = `{"version":"` + wscVersion + `","cli":"wsc-go"}`
)

var daemonSafeCmds = map[string]bool{
	"fetch":     true,
	"read":      true,
	"map":       true,
	"apis":      true,
	"extract":   true,
	"search":    true,
	"research":  true,
	"memory":    true,
	"tree":      true,
	"graph":     true,
	"watch":     true,
	"warc":      true,
	"llms":      true,
	"platforms": true,
	"modules":   true,
	"doctor":    true,
	"audit":     true,
	"canary":    true,
	"bench":     true,
}

var daemonBypassExactEnv = map[string]bool{
	"HTTP_PROXY":          true,
	"HTTPS_PROXY":         true,
	"ALL_PROXY":           true,
	"NO_PROXY":            true,
	"PYTEST_CURRENT_TEST": true,
	"CUA_DRIVER_BIN":      true,
	"CUA_DRIVER_SOCKET":   true,
}

type daemonState struct {
	Port            int    `json:"port"`
	Token           string `json:"token"`
	Version         string `json:"version"`
	ProtocolVersion int    `json:"protocol_version"`
}

type daemonRunReq struct {
	Argv []string `json:"argv"`
	Cwd  string   `json:"cwd"`
}

type daemonRunResp struct {
	OK     bool   `json:"ok"`
	RC     int    `json:"rc"`
	Stdout string `json:"stdout"`
	Stderr string `json:"stderr"`
}

func appRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_APP_ROOT")); v != "" {
		return v
	}
	if runtime.GOOS == "windows" {
		if _, err := os.Stat(`D:\Apps`); err == nil {
			return `D:\Apps\WebSearchCrawl`
		}
		if _, err := os.Stat(`D:\`); err == nil {
			return `D:\Apps\WebSearchCrawl`
		}
		if localApp := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); localApp != "" {
			return filepath.Join(localApp, "WebSearchCrawl")
		}
		home, _ := os.UserHomeDir()
		return filepath.Join(home, ".web-search-crawl")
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

func hasDaemonBypassEnv() bool {
	for _, kv := range os.Environ() {
		idx := strings.IndexByte(kv, '=')
		if idx <= 0 {
			continue
		}
		val := strings.TrimSpace(kv[idx+1:])
		if val == "" {
			continue
		}
		key := strings.ToUpper(kv[:idx])
		if daemonBypassExactEnv[key] ||
			strings.HasPrefix(key, "WSC_") ||
			strings.HasPrefix(key, "CLOUDFLARE_") ||
			strings.HasSuffix(key, "_DISABLED") ||
			strings.HasSuffix(key, "_API_KEY") {
			return true
		}
	}
	return false
}

func isMemoryIngestInvocation(args []string) bool {
	if len(args) == 0 || args[0] != "memory" {
		return false
	}
	for _, a := range args[1:] {
		if a == "ingest" {
			return true
		}
	}
	return false
}

func daemonStateFileName() string {
	if runtime.GOOS == "windows" {
		return "daemon.win.json"
	}
	return "daemon.posix.json"
}

func tryWarmDaemon(args []string) (int, bool) {
	if len(args) == 0 || hasDaemonBypassEnv() {
		return 0, false
	}
	if !daemonSafeCmds[args[0]] {
		return 0, false
	}
	for _, a := range args {
		if a == "-h" || a == "--help" {
			return 0, false
		}
	}
	// Route all `memory ingest` invocations directly so argparse variations and piped stdin never diverge.
	if isMemoryIngestInvocation(args) {
		return 0, false
	}
	statePath := filepath.Join(appRoot(), "state", daemonStateFileName())
	rawState, err := os.ReadFile(statePath)
	if err != nil {
		return 0, false
	}
	var st daemonState
	if err := json.Unmarshal(rawState, &st); err != nil || st.Port <= 0 || st.Token == "" {
		return 0, false
	}
	if st.ProtocolVersion != daemonProtocolVersion || (st.Version != "" && st.Version != wscVersion) {
		return 0, false
	}
	wd, _ := os.Getwd()
	bodyBytes, err := json.Marshal(daemonRunReq{Argv: args, Cwd: wd})
	if err != nil {
		return 0, false
	}
	// Quick loopback dial check so dead daemons fall back cleanly without risk of post-send double execution
	probeConn, dialErr := (&net.Dialer{Timeout: 300 * time.Millisecond}).Dial("tcp", fmt.Sprintf("127.0.0.1:%d", st.Port))
	if dialErr != nil {
		return 0, false
	}
	_ = probeConn.Close()
	client := &http.Client{
		Timeout: 180 * time.Second,
		Transport: &http.Transport{
			Proxy:       nil,
			DialContext: (&net.Dialer{Timeout: 300 * time.Millisecond}).DialContext,
		},
	}

	endpoint := fmt.Sprintf("http://127.0.0.1:%d/run", st.Port)
	req, err := http.NewRequest(http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return 0, false
	}
	req.Header.Set("Authorization", "Bearer "+st.Token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		fmt.Fprintf(os.Stderr, "wsc warm daemon error (not re-running to avoid duplicate side effects): %v\n", err)
		return 1, true
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusServiceUnavailable {
		return 0, false
	}
	if resp.StatusCode != http.StatusOK {
		fmt.Fprintf(os.Stderr, "wsc warm daemon returned HTTP %d\n", resp.StatusCode)
		return 1, true
	}
	respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 32*1024*1024))
	if err != nil {
		fmt.Fprintf(os.Stderr, "wsc warm daemon read error: %v\n", err)
		return 1, true
	}
	var out daemonRunResp
	if err := json.Unmarshal(respBytes, &out); err != nil {
		fmt.Fprintf(os.Stderr, "wsc warm daemon response truncated or invalid JSON: %v\n", err)
		return 1, true
	}
	if out.Stdout != "" {
		_, _ = os.Stdout.WriteString(out.Stdout)
	}
	if out.Stderr != "" {
		_, _ = os.Stderr.WriteString(out.Stderr)
	}
	return out.RC, true
}

func main() {
	if len(os.Args) < 2 || os.Args[1] == "-h" || os.Args[1] == "--help" || os.Args[1] == "help" {
		fmt.Print(`wsc — WebSearchCrawl v4.3 Native Go Thin CLI (6-layer OSS-first orchestrator)

Usage:
  wsc --version                      Instant native version JSON
  wsc fetch|read <url> [--engine E] [--shadow]  auto|http|wreq|shadow|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox
  wsc map <domain> [--source S]      Crawl4AI AsyncUrlSeeder + /llms.txt (sitemap|cc|sitemap+cc|llms|sitemap+cc+llms)
  wsc llms <domain> [--max-shards N] Discover /llms.txt, /llms-full.txt, and same-origin doc shards (0 browser)
  wsc batch <url...> [--engine E]    Crawl4AI MemoryAdaptiveDispatcher / Scrapling AsyncStealthySession pool
  wsc apis <url|file.har> [--replay] Shadow XHR/JSON API discovery, HAR compilation, & $0 HTTP replay
  wsc site <url> [--depth N]         Crawl4AI deep crawl (FilterChain + BM25ContentFilter + CacheMode)
  wsc search [platform] <query>      59-platform + Tier-0 .env + first-party GitHub/arXiv + ddgs + openserp + mcporter + rensa + Qwen3 rerank
  wsc research <query> [--rounds N]  Multi-round iterative deep_loop research (schema_version=2)
  wsc doc <path_or_url> [--deep|--ocr] pdf_oxide (Rust) / RTX GPU OCR / isolated Docling / markitdown / yt-dlp
  wsc extract <url> [--css JSON] [--base-selector SEL] [--tables]  Scrapling row-scoped CSS & Lexbor table extractor
  wsc memory <search|ingest|stats|optimize>  LanceDB native hybrid RRFReranker + BTree + RTX Qwen3
  wsc tree <file> <query>            PageIndex hierarchical TOC tree query
  wsc graph <add|query>              Embedded bi-temporal knowledge graph (SQLite WAL)
  wsc watch <add|list|check> [url]   Zero-token ETag/304 + single-truth archive diff
  wsc vision <img.png> <target>      CuaDriver live UIA + local RTX Qwen3-VL loopback
  wsc warc <file.warc.gz> [--contract] Official warcio ISO 28500 replay & offline golden-contract verification
  wsc daemon <start|stop|status>     Warm loopback daemon for sub-50ms hot Go CLI execution (120s idle auto-exit)
  wsc platforms | modules | doctor | audit | canary | bench
`)
		return
	}
	if os.Args[1] == "-v" || os.Args[1] == "--version" || os.Args[1] == "version" {
		fmt.Println(versionJSON)
		return
	}
	if rc, handled := tryWarmDaemon(os.Args[1:]); handled {
		if rc != 0 {
			os.Exit(rc)
		}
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
