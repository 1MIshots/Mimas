package main

import (
	"bufio"
	"os"
	"os/signal"
	"syscall"
)

// readHidden reads one line from the terminal with echo off. Echo is turned
// back on afterwards, also when the tool is interrupted during the prompt.
func readHidden(r *bufio.Reader) (string, error) {
	restore, err := echoOff()
	if err != nil {
		return "", err
	}
	stop := make(chan os.Signal, 1)
	signal.Notify(stop, os.Interrupt, syscall.SIGTERM)
	done := make(chan struct{})
	go func() {
		select {
		case <-stop:
			restore()
			os.Exit(130)
		case <-done:
		}
	}()
	defer func() {
		close(done)
		signal.Stop(stop)
		restore()
	}()
	return r.ReadString('\n')
}
