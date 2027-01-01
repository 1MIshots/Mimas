// Package keypurpose is the non-secret registry shared by schema validation
// and envelope encryption (ADR-0003). It has no database dependencies.
package keypurpose

// List gives the purposes of data keys that encrypt (secret-encrypted
// columns may name only these).
func List() []string {
	return []string{"node-credential", "subscription-token", "integration-secret", "engine-private", "totp-seed", BackupTelegramToken}
}

// BackupTelegramToken protects only the optional separate backup bot's
// token (ADR-0029), never another integration's credentials.
const BackupTelegramToken = "backup-telegram-token"

// LoginThrottle is the purpose of the HMAC key of the login counters
// (ADR-0028). It never encrypts: no column and no envelope may name it.
const LoginThrottle = "login-throttle"

// Registry gives every purpose kept in the key registry.
func Registry() []string {
	return append(List(), LoginThrottle)
}
