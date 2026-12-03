package auth

import (
	"errors"
	"testing"
)

// ADR-0023 at the service level: roles, disabled accounts, sessions bound to
// the way they were issued, the separate CSRF token.

func TestADisabledAccountNeitherLogsInNorKeepsASession(t *testing.T) {
	app, owner := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	if _, err := s.CreateAdmin(testCtx(t), "olga", password, RoleOperator); err != nil {
		t.Fatal(err)
	}
	session, err := s.Login(testCtx(t), "olga", password)
	if err != nil {
		t.Fatal(err)
	}
	if session.Role != RoleOperator {
		t.Fatalf("role %q", session.Role)
	}
	p, err := s.Authenticate(testCtx(t), session.Token)
	if err != nil || p.Role != RoleOperator {
		t.Fatalf("principal %+v %v", p, err)
	}
	// Disabled behind the service's back (no revocation): still refused.
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.admins SET disabled_at = now() WHERE username = 'olga'`); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Authenticate(testCtx(t), session.Token); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("session of a disabled account: %v", err)
	}
	if _, err := s.Login(testCtx(t), "olga", password); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatalf("login of a disabled account: %v", err)
	}
}

func TestCookieSessionsNeedTheirOwnCSRFToken(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	web, err := s.LoginWeb(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	other, err := s.LoginWeb(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	if web.CSRF == "" || web.CSRF == web.Token || digestEqual(web.CSRF, web.Token) {
		t.Fatal("the CSRF token is not a separate value")
	}
	for name, csrf := range map[string]string{"none": "", "another session's": other.CSRF, "the session token": web.Token,
		"malformed": "mimas_csrf_x"} {
		if _, err := s.AuthenticateCookie(testCtx(t), web.Token, csrf, true); !errors.Is(err, ErrCSRF) {
			t.Errorf("%s CSRF token: %v", name, err)
		}
	}
	if p, err := s.AuthenticateCookie(testCtx(t), web.Token, web.CSRF, true); err != nil || p.Role != RoleAdministrator {
		t.Fatalf("right CSRF token: %+v %v", p, err)
	}
	if _, err := s.AuthenticateCookie(testCtx(t), web.Token, "", false); err != nil {
		t.Fatalf("a read needs no CSRF token: %v", err)
	}
	if _, err := s.Authenticate(testCtx(t), web.Token); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("cookie session as Bearer: %v", err)
	}
	bearer, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.AuthenticateCookie(testCtx(t), bearer.Token, "", false); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("Bearer session as cookie: %v", err)
	}
	if bearer.CSRF != "" {
		t.Fatal("a Bearer session got a CSRF token")
	}
}

func digestEqual(a, b string) bool { return string(digest(a)) == string(digest(b)) }

func TestTheLastAdministratorCannotBeDemotedOrDisabled(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	var id string
	if err := app.QueryRow(testCtx(t), `SELECT id::text FROM mimas.admins WHERE username = 'admin'`).Scan(&id); err != nil {
		t.Fatal(err)
	}
	operator, yes := RoleOperator, true
	for name, change := range map[string]AdminChange{"demote": {Role: &operator}, "disable": {Disabled: &yes}} {
		if err := s.UpdateAdmin(testCtx(t), id, change); !errors.Is(err, ErrLastAdministrator) {
			t.Errorf("%s: %v", name, err)
		}
	}
	second, err := s.CreateAdmin(testCtx(t), "second", password, RoleAdministrator)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.UpdateAdmin(testCtx(t), id, AdminChange{Role: &operator}); err != nil {
		t.Fatalf("demote with another administrator: %v", err)
	}
	if err := s.UpdateAdmin(testCtx(t), second.ID, AdminChange{Disabled: &yes}); !errors.Is(err, ErrLastAdministrator) {
		t.Fatalf("disable the new last administrator: %v", err)
	}
}
