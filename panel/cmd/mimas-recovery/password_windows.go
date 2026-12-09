//go:build windows

package main

import (
	"os"

	"golang.org/x/sys/windows"
)

func stdinTerminal() bool {
	var mode uint32
	return windows.GetConsoleMode(windows.Handle(os.Stdin.Fd()), &mode) == nil
}

// echoOff turns echo off in the console (PowerShell, cmd, Windows Terminal)
// and returns the function that restores its previous mode.
func echoOff() (func(), error) {
	console := windows.Handle(os.Stdin.Fd())
	var old uint32
	if err := windows.GetConsoleMode(console, &old); err != nil {
		return nil, err
	}
	quiet := old&^windows.ENABLE_ECHO_INPUT | windows.ENABLE_LINE_INPUT | windows.ENABLE_PROCESSED_INPUT
	if err := windows.SetConsoleMode(console, quiet); err != nil {
		return nil, err
	}
	return func() { _ = windows.SetConsoleMode(console, old) }, nil
}
