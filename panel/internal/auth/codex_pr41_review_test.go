package auth

import (
	"errors"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Review #41: rotate after the successful login has fetched its final key
// snapshot, then let other logins write a counter under the NEW version.
// A committed successful login must clear the currently acting versions.
func TestCodexPR41SuccessClearsCountersIfRotationFollowsFinalKeyRead(t *testing.T) {
	hooked := &hookedKeys{}
	e := newThrottleEnv(t, func(inner ThrottleKeys) ThrottleKeys {
		hooked.inner = inner
		return hooked
	})
	retireVersion0(t, e)
	peer, err := NewService(e.app, fast, DefaultPolicy(), e.ring)
	if err != nil {
		t.Fatal(err)
	}
	var after []panelcrypto.ThrottleKey
	hooked.hook = func(call int32) {
		if call != 2 {
			return
		}
		if err := e.ring.RotateDEK(testCtx(t), "login-throttle"); err != nil {
			t.Fatal(err)
		}
		after = e.keys(t)
		// Real parallel-login work, scheduled deterministically before
		// the successful login's DELETE/session transaction begins.
		for i := 0; i < 5; i++ {
			_, err := peer.Login(testCtx(t), "admin", "wrong-password")
			var locked *LockedError
			if !errors.Is(err, ErrInvalidCredentials) && !errors.As(err, &locked) {
				t.Fatalf("peer login: %v", err)
			}
		}
	}
	if _, err := e.s.Login(testCtx(t), "admin", password); err != nil {
		t.Fatal(err)
	}
	if r := e.row(t, after[0]); r.exists {
		_, nextErr := e.s.Login(testCtx(t), "admin", password)
		var locked *LockedError
		t.Fatalf("successful login left the current-version counter: version=%d failures=%d locked=%v; next valid-password login locked=%v", after[0].Version, r.failures, r.locked, errors.As(nextErr, &locked))
	}
}
