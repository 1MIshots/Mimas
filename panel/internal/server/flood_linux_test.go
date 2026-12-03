//go:build linux

package server

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// The flood test runs the server in a separate process so that the memory
// it measures is the server's alone (owner, 2026-12-03: a flood of requests
// filled the memory of a Remnawave server until it hung).
const (
	floodChildEnv   = "MIMAS_FLOOD_CHILD_TOTAL"
	floodListening  = "flood-child-listening "
	floodTotal      = 256  // the child's connection limit
	floodConns      = 3000 // connections the flood opens and holds
	floodHeaderSize = 60 << 10
	// The peak resident memory the server may reach under the flood. The
	// race detector multiplies memory about five times, so its build has its
	// own bound. Measured (panel/FLOOD-REPORT.md): with the limit about 36 MiB
	// (race: 168 MiB), without it about 277 MiB (race: 1.5 GiB).
	floodPeakBound     = 96 << 20
	floodPeakBoundRace = 512 << 20
)

func floodBound() int {
	if raceDetector {
		return floodPeakBoundRace
	}
	return floodPeakBound
}

// TestFloodChild is the server process of TestFloodKeepsServerMemoryBounded.
func TestFloodChild(t *testing.T) {
	value := os.Getenv(floodChildEnv)
	if value == "" {
		t.Skip("helper process of TestFloodKeepsServerMemoryBounded")
	}
	total, err := strconv.Atoi(value)
	if err != nil {
		t.Fatal(err)
	}
	inner, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listener, err := Limit(inner, Limits{Total: total}, nil)
	if err != nil {
		t.Fatal(err)
	}
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, http.MaxBytesReader(w, r.Body, 16<<10))
		_, _ = io.WriteString(w, "ok")
	})
	go func() { _ = New(handler).Serve(listener) }()
	fmt.Printf("%s%s\n", floodListening, inner.Addr())
	_, _ = io.Copy(io.Discard, os.Stdin) // the parent closes stdin to stop the child
	os.Exit(0)
}

// residentKiB reads a field (VmRSS, VmHWM) of /proc/<pid>/status in KiB.
func residentKiB(t *testing.T, pid int, field string) int {
	t.Helper()
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/status", pid))
	if err != nil {
		t.Fatal(err)
	}
	for _, line := range strings.Split(string(data), "\n") {
		if rest, ok := strings.CutPrefix(line, field+":"); ok {
			kib, err := strconv.Atoi(strings.TrimSuffix(strings.TrimSpace(rest), " kB"))
			if err != nil {
				t.Fatal(err)
			}
			return kib
		}
	}
	t.Fatalf("no %s in /proc/%d/status", field, pid)
	return 0
}

func TestFloodKeepsServerMemoryBounded(t *testing.T) {
	if testing.Short() {
		t.Skip("opens thousands of connections")
	}
	child := exec.Command(os.Args[0], "-test.run=^TestFloodChild$", "-test.count=1")
	child.Env = append(os.Environ(), fmt.Sprintf("%s=%d", floodChildEnv, floodTotal))
	stdin, err := child.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	stdout, err := child.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	child.Stderr = os.Stderr
	if err := child.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = stdin.Close()
		done := make(chan struct{})
		go func() { _ = child.Wait(); close(done) }()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			_ = child.Process.Kill()
			<-done
		}
	})
	lines := bufio.NewScanner(stdout)
	address := ""
	for lines.Scan() {
		if rest, ok := strings.CutPrefix(lines.Text(), floodListening); ok {
			address = rest
			break
		}
	}
	if address == "" {
		t.Fatal("the server process did not start")
	}
	go func() { _, _ = io.Copy(io.Discard, stdout) }()
	baseline := residentKiB(t, child.Process.Pid, "VmRSS")

	// Every flood connection sends almost MaxHeaderBytes of headers and
	// never finishes them, so the server keeps reading and holding them.
	var request strings.Builder
	request.WriteString("POST / HTTP/1.1\r\nHost: flood\r\n")
	for i := 0; request.Len() < floodHeaderSize; i++ {
		fmt.Fprintf(&request, "X-Flood-%d: %s\r\n", i, strings.Repeat("a", 1000))
	}
	payload := []byte(request.String())
	var mu sync.Mutex
	held := make([]net.Conn, 0, floodConns)
	work := make(chan struct{})
	var wg sync.WaitGroup
	for w := 0; w < 64; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for range work {
				c, err := net.DialTimeout("tcp", address, 5*time.Second)
				if err != nil {
					continue
				}
				_ = c.SetWriteDeadline(time.Now().Add(2 * time.Second))
				_, _ = c.Write(payload) // a connection over the limit is closed: the write may fail
				mu.Lock()
				held = append(held, c)
				mu.Unlock()
			}
		}()
	}
	for i := 0; i < floodConns; i++ {
		work <- struct{}{}
	}
	close(work)
	wg.Wait()
	time.Sleep(time.Second) // let the server read what it accepted
	peak := residentKiB(t, child.Process.Pid, "VmHWM")
	t.Logf("server memory: %d KiB before the flood, peak %d KiB with %d connections held (limit %d)",
		baseline, peak, len(held), floodTotal)
	for _, c := range held {
		_ = c.Close()
	}
	if peak*1024 > floodBound() {
		t.Fatalf("server peak memory %d KiB is over the bound of %d KiB", peak, floodBound()>>10)
	}

	// Once the flood ends, the places are free and the server answers again.
	deadline := time.Now().Add(10 * time.Second)
	for {
		resp, err := (&http.Client{Timeout: time.Second}).Get("http://" + address + "/")
		if err == nil {
			body, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK && string(body) == "ok" {
				return
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("the server does not answer after the flood: %v", err)
		}
		time.Sleep(50 * time.Millisecond)
	}
}
