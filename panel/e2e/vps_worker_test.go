//go:build vpsdrill && linux

package e2e

import (
	"bufio"
	"net/url"
	"os"
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// The only caller is the transient service in testdata/restore-host.sh.
// Neither the existing installation nor the system PostgreSQL is used.
func TestRestoreHostWorker(t *testing.T) {
	if os.Getenv("MIMAS_DRILL_WORKER") != "1" {
		t.Skip("requires isolated step 11 service")
	}
	u, err := url.Parse(dbtest.AdminURL(t))
	if err != nil || u.Host != "127.0.0.1:55431" || u.User.Username() != "mimas-step11" || os.Getenv("RUNTIME_DIRECTORY") != "/run/mimas-step11" {
		t.Fatal("unexpected drill environment")
	}

	input := drillReader(os.Stdin)
	var setup drillSetup
	readDrill(t, input, &setup)

	result := runA2(t, "./panel", os.Getenv("RUNTIME_DIRECTORY"), setup, remoteOperator{t, input})
	sendDrill(t, os.Stdout, result)
}

type remoteOperator struct {
	t     *testing.T
	input *bufio.Scanner
}

func (op remoteOperator) store(copy drillCopy) {
	sendDrill(op.t, os.Stdout, copy)
	var verified string
	readDrill(op.t, op.input, &verified)
	if verified != copy.Digest {
		op.t.Fatal("waiting for off-host verification")
	}
}

func (op remoteOperator) retrieve() drillReturn {
	sendDrill(op.t, os.Stdout, "source stopped")
	var returned drillReturn
	readDrill(op.t, op.input, &returned)
	return returned
}

func (op remoteOperator) sign(ask drillChallenge) string {
	sendDrill(op.t, os.Stdout, ask)
	var signed string
	readDrill(op.t, op.input, &signed)
	return signed
}
