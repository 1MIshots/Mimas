// Package keypurpose is the non-secret registry shared by schema validation
// and envelope encryption (ADR-0003). It has no database dependencies.
package keypurpose

func List() []string {
	return []string{"node-credential", "subscription-token", "integration-secret", "engine-private", "totp-seed"}
}
