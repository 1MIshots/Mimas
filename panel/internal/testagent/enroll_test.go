package testagent

import (
	"context"
	"crypto/ed25519"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509/pkix"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// enrollReply serves one enrollment reply with fields replaced by change.
func enrollReply(t *testing.T, change func(map[string]any)) (*httptest.Server, *x509.CertPool) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "node"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	public, _, _ := ed25519.GenerateKey(rand.Reader)
	reply := map[string]any{"node_id": "node-a", "control_epoch": 1,
		"certificate":         string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})),
		"panel_id":            strings.Repeat("ab", 32),
		"recovery_public_key": epochadvance.FormatPublicKey(public)}
	change(reply)
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(reply)
	}))
	t.Cleanup(srv.Close)
	roots := x509.NewCertPool()
	roots.AddCert(srv.Certificate())
	return srv, roots
}

// The agent pins the recovery key and panel_id at enrollment and refuses an
// enrollment without them: such a node could never accept a new epoch.
func TestEnrollPinsRecoveryKeyAndPanelID(t *testing.T) {
	var sent map[string]any
	srv, roots := enrollReply(t, func(r map[string]any) { sent = r })
	a, err := Enroll(context.Background(), strings.TrimPrefix(srv.URL, "https://"), roots, "token")
	if err != nil {
		t.Fatal(err)
	}
	if a.PanelID() != sent["panel_id"] || epochadvance.FormatPublicKey(a.RecoveryKey()) != sent["recovery_public_key"] {
		t.Fatalf("pinned %s %x", a.PanelID(), a.RecoveryKey())
	}
	for name, change := range map[string]func(map[string]any){
		"no recovery key":     func(r map[string]any) { delete(r, "recovery_public_key") },
		"malformed key":       func(r map[string]any) { r["recovery_public_key"] = "mimas-recovery-v1:AAAA" },
		"no panel_id":         func(r map[string]any) { delete(r, "panel_id") },
		"upper-case panel_id": func(r map[string]any) { r["panel_id"] = strings.Repeat("AB", 32) },
		"short panel_id":      func(r map[string]any) { r["panel_id"] = "ab" },
	} {
		srv, roots := enrollReply(t, change)
		if _, err := Enroll(context.Background(), strings.TrimPrefix(srv.URL, "https://"), roots, "token"); err == nil {
			t.Errorf("%s: enrolled", name)
		}
	}
}
