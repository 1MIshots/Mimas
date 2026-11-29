package schema

import (
	"context"
	"fmt"

	"github.com/pressly/goose/v3"
)

// downToZeroForTests rolls every migration back. Development only: production
// migrations are forward-only (ADR-0002), so the binary has no down command.
func downToZeroForTests(ctx context.Context, url string) error {
	return withProvider(ctx, url, func(p *goose.Provider) error {
		if _, err := p.DownTo(ctx, 0); err != nil {
			return fmt.Errorf("down: %w", err)
		}
		return nil
	})
}
