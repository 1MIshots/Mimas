// Package page reads the paging parameters of the administrative API
// (§14.7, §2.1): every list is returned in pages of a bounded size, in a
// stable order by a unique key, and the reply names the key to continue
// after. Nothing is cut silently.
package page

import (
	"errors"
	"fmt"
	"net/url"
	"strconv"
)

const (
	// DefaultLimit is the page size when none is asked for.
	DefaultLimit = 100
	// MaxLimit bounds one page.
	MaxLimit = 500
	maxAfter = 128
)

// ErrInvalid: a bad limit or cursor.
var ErrInvalid = errors.New("invalid page request")

// Request is one page request: the items after the key After (all from the
// start when empty), at most Limit of them.
type Request struct {
	After string
	Limit int
}

// Parse reads limit and after from a query.
func Parse(q url.Values) (Request, error) {
	r := Request{After: q.Get("after"), Limit: DefaultLimit}
	if v := q.Get("limit"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > MaxLimit {
			return Request{}, fmt.Errorf("%w: limit must be 1-%d", ErrInvalid, MaxLimit)
		}
		r.Limit = n
	}
	if len(r.After) > maxAfter {
		return Request{}, fmt.Errorf("%w: after is too long", ErrInvalid)
	}
	return r, nil
}

// Next is the cursor of the next page: the key of the last item when the
// page is full, empty when the list ended.
func Next(count, limit int, lastKey string) any {
	if count < limit || count == 0 {
		return nil
	}
	return lastKey
}
