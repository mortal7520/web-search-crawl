package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type daemonState struct {
	Host  string `json:"host"`
	Port  int    `json:"port"`
	PID   int    `json:"pid"`
	Token string `json:"token"`
}

func defaultAppRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_APP_ROOT")); v != "" {
		return v
	}
	// Auto-detect <AppRoot> when wsc.exe runs from <AppRoot>\bin\wsc.exe
	if exe, err := os.Executable(); err == nil {
		binDir := filepath.Dir(exe)
		if strings.EqualFold(filepath.Base(binDir), "bin") {
			candidate := filepath.Dir(binDir)
			if st, statErr := os.Stat(candidate); statErr == nil && st.IsDir() {
				return candidate
			}
		}
	}
	legacy := `D:\Apps\WebSearchCrawl`
	if st, err := os.Stat(legacy); err == nil && st.IsDir() {
		return legacy
	}
	if localApp := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); localApp != "" {
		return filepath.Join(localApp, "WebSearchCrawl")
	}
	return legacy
}

func defaultSrcRoot() string {
	if v := strings.TrimSpace(os.Getenv("WSC_SRC_ROOT")); v != "" {
		return v
	}
	ptrPath := filepath.Join(defaultAppRoot(), "config", "src_root.txt")
	if b, err := os.ReadFile(ptrPath); err == nil {
		if resolved := strings.TrimSpace(string(b)); resolved != "" {
			return resolved
		}
	}
	return `D:\workspace\web-search-crawl`
}

func stateFilePath() string {
	if v := os.Getenv("WSC_DAEMON_STATE"); v != "" {
		return v
	}
	return filepath.Join(defaultAppRoot(), "state", "daemon.json")
}

func readState() (*daemonState, error) {
	b, err := os.ReadFile(stateFilePath())
	if err != nil {
		return nil, err
	}
	var st daemonState
	if err := json.Unmarshal(b, &st); err != nil {
		return nil, err
	}
	if st.Port <= 0 || st.Token == "" {
		return nil, fmt.Errorf("invalid daemon state")
	}
	if st.Host == "" {
		st.Host = "127.0.0.1"
	}
	return &st, nil
}

func httpClient(timeout time.Duration) *http.Client {
	return &http.Client{Timeout: timeout}
}

func healthCheck(st *daemonState) bool {
	url := fmt.Sprintf("http://%s:%d/v1/health", st.Host, st.Port)
	req, _ := http.NewRequest("GET", url, nil)
	req.Header.Set("Authorization", "Bearer "+st.Token)
	resp, err := httpClient(1200 * time.Millisecond).Do(req)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	return resp.StatusCode == 200
}

func ensureDaemon() (*daemonState, error) {
	if st, err := readState(); err == nil && healthCheck(st) {
		return st, nil
	}
	pyExe := filepath.Join(defaultAppRoot(), "venv", "Scripts", "python.exe")
	srvPy := filepath.Join(defaultSrcRoot(), "daemon", "server.py")
	cmd := exec.Command(pyExe, srvPy, "--state-file", stateFilePath())
	cmd.Stdout = nil
	cmd.Stderr = nil
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	_ = cmd.Process.Release()
	deadline := time.Now().Add(8 * time.Second)
	for time.Now().Before(deadline) {
		if st, err := readState(); err == nil && healthCheck(st) {
			return st, nil
		}
		time.Sleep(60 * time.Millisecond)
	}
	return nil, fmt.Errorf("warm daemon did not become ready in time")
}

func dispatch(op string, args map[string]any) (int, string, error) {
	st, err := ensureDaemon()
	if err != nil {
		return 1, "", err
	}
	payload := map[string]any{"op": op, "args": args}
	body, _ := json.Marshal(payload)
	url := fmt.Sprintf("http://%s:%d/v1/dispatch", st.Host, st.Port)
	req, _ := http.NewRequest("POST", url, bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+st.Token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := httpClient(60 * time.Second).Do(req)
	if err != nil {
		return 1, "", err
	}
	defer resp.Body.Close()
	out, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 400 {
		return 1, string(out), nil
	}
	return 0, string(out), nil
}

func printHelp() {
	fmt.Print(`wsc — WebSearchCrawl v3.0 Native Go Thin CLI (zero Python cold-start)

Usage:
  wsc --help                         Instant native help (<10 ms)
  wsc --version                      Print native CLI & stack version JSON
  wsc ping                           Ping warm daemon over 127.0.0.1 Keep-Alive
  wsc health                         Return warm daemon status JSON
  wsc shutdown                       Gracefully stop warm daemon
  wsc stats [--days N]               Telemetry ledger summary
  wsc memory stats                   Hybrid SQLite+sqlite-vec/usearch memory stats
  wsc memory search <query>          Hybrid memory search
  wsc fetch <url> [--engine E]       Fetch URL via warm daemon (auto|http|pool|modular)
  wsc modular-fetch <url>            Fetch URL directly through v3 detachable capsule slots
  wsc doc <path> [--doc-deep]        Convert PDF/Office via pdf_oxide/xberg/docling
  wsc watch list                     List active zero-token semantic watches
  wsc graph <query>                  Query 3-table SQLite 2-hop ego PPR knowledge graph
  wsc warc replay <url>              Deterministic offline ISO 28500 WARC replay
  wsc capsules                       Inspect active vs detached v3.0 capability slots
  wsc audit                          Run tach.toml AST boundary & SPDX license allowlist gate
  wsc canary                         Run offline WARC declarative contract suite
  wsc bench ab                       Run v2 vs v3 shadow A/B benchmark suite
`)
}

func main() {
	args := os.Args[1:]
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" || args[0] == "help" {
		printHelp()
		return
	}
	cmd := strings.ToLower(args[0])
	if cmd == "-v" || cmd == "--version" || cmd == "version" {
		fmt.Println(`{"version":"3.0.0","cli":"wsc-go"}`)
		return
	}
	switch cmd {
	case "ping":
		rc, out, err := dispatch("ping", map[string]any{"ts": time.Now().Unix()})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "health":
		st, err := ensureDaemon()
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		url := fmt.Sprintf("http://%s:%d/v1/health", st.Host, st.Port)
		req, _ := http.NewRequest("GET", url, nil)
		req.Header.Set("Authorization", "Bearer "+st.Token)
		resp, err := httpClient(5 * time.Second).Do(req)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		defer resp.Body.Close()
		b, _ := io.ReadAll(resp.Body)
		fmt.Println(string(b))
	case "shutdown":
		st, err := readState()
		if err != nil {
			fmt.Println(`{"ok":true,"already_stopped":true}`)
			return
		}
		url := fmt.Sprintf("http://%s:%d/v1/shutdown", st.Host, st.Port)
		req, _ := http.NewRequest("POST", url, nil)
		req.Header.Set("Authorization", "Bearer "+st.Token)
		resp, err := httpClient(5 * time.Second).Do(req)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		defer resp.Body.Close()
		b, _ := io.ReadAll(resp.Body)
		fmt.Println(string(b))
	case "stats":
		rc, out, err := dispatch("stats", map[string]any{"days": 7})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "memory":
		if len(args) >= 2 && args[1] == "stats" {
			rc, out, err := dispatch("memory_stats", map[string]any{})
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(1)
			}
			fmt.Println(out)
			os.Exit(rc)
		}
		if len(args) >= 3 && args[1] == "search" {
			rc, out, err := dispatch("memory_search", map[string]any{"query": strings.Join(args[2:], " ")})
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(1)
			}
			fmt.Println(out)
			os.Exit(rc)
		}
		printHelp()
		os.Exit(2)
	case "fetch":
		if len(args) < 2 {
			fmt.Fprintln(os.Stderr, "usage: wsc fetch <url> [--engine auto]")
			os.Exit(2)
		}
		opArgs := map[string]any{"url": args[1], "engine": "auto"}
		for i := 2; i < len(args)-1; i++ {
			if args[i] == "--engine" || args[i] == "-e" {
				opArgs["engine"] = args[i+1]
			}
		}
		rc, out, err := dispatch("fetch", opArgs)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "doc":
		if len(args) < 2 {
			fmt.Fprintln(os.Stderr, "usage: wsc doc <path> [--doc-deep]")
			os.Exit(2)
		}
		docDeep := false
		for _, a := range args[2:] {
			if a == "--doc-deep" {
				docDeep = true
			}
		}
		rc, out, err := dispatch("doc", map[string]any{"path": args[1], "doc_deep": docDeep})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "watch":
		rc, out, err := dispatch("watch_list", map[string]any{})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "graph":
		if len(args) < 2 {
			fmt.Fprintln(os.Stderr, "usage: wsc graph <query>")
			os.Exit(2)
		}
		rc, out, err := dispatch("graph_search", map[string]any{"query": strings.Join(args[1:], " ")})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "warc":
		if len(args) < 3 || args[1] != "replay" {
			fmt.Fprintln(os.Stderr, "usage: wsc warc replay <url>")
			os.Exit(2)
		}
		rc, out, err := dispatch("warc_replay", map[string]any{"url": args[2]})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "capsules":
		rc, out, err := dispatch("capsules", map[string]any{})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "audit":
		rc, out, err := dispatch("audit", map[string]any{"strict": true})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "canary":
		rc, out, err := dispatch("canary", map[string]any{})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "modular-fetch":
		if len(args) < 2 {
			fmt.Fprintln(os.Stderr, "usage: wsc modular-fetch <url>")
			os.Exit(2)
		}
		rc, out, err := dispatch("modular_fetch", map[string]any{"url": args[1], "engine": "auto"})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	case "bench":
		if len(args) < 2 || strings.ToLower(args[1]) != "ab" {
			fmt.Fprintln(os.Stderr, "usage: wsc bench ab")
			os.Exit(2)
		}
		rc, out, err := dispatch("bench_ab", map[string]any{"iterations": 25})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(out)
		os.Exit(rc)
	default:
		fmt.Fprintf(os.Stderr, "unknown command: %s\n", cmd)
		printHelp()
		os.Exit(2)
	}
}
