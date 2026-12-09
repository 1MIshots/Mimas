//go:build !linux && !windows

package main

import "errors"

// Other systems are not supported (ADR-0024: Linux or the owner's Windows
// computer, decision В9-3-а). Standard input counts as a terminal here, so
// the tool refuses to read a password rather than show it.
func stdinTerminal() bool { return true }

func echoOff() (func(), error) {
	return nil, errors.New("hidden password input is supported on Linux and Windows only")
}
