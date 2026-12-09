//go:build linux

package main

import (
	"os"

	"golang.org/x/sys/unix"
)

func stdinTerminal() bool {
	_, err := unix.IoctlGetTermios(int(os.Stdin.Fd()), unix.TCGETS)
	return err == nil
}

func echoOff() (func(), error) { return echoOffFd(int(os.Stdin.Fd())) }

// echoOffFd turns echo off on a terminal and returns the function that
// restores its previous settings. Lines are still read whole (ICANON).
func echoOffFd(fd int) (func(), error) {
	old, err := unix.IoctlGetTermios(fd, unix.TCGETS)
	if err != nil {
		return nil, err
	}
	quiet := *old
	quiet.Lflag &^= unix.ECHO
	quiet.Lflag |= unix.ICANON | unix.ISIG
	if err := unix.IoctlSetTermios(fd, unix.TCSETS, &quiet); err != nil {
		return nil, err
	}
	return func() { _ = unix.IoctlSetTermios(fd, unix.TCSETS, old) }, nil
}
