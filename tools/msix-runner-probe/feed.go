// Serve just the two probe files. ServeFile supports HEAD and range requests.
package main

import (
	"log"
	"net/http"
	"time"
)

func main() {
	mux := http.NewServeMux()
	for _, name := range []string{"probe.appinstaller", "probe.msix"} {
		mux.HandleFunc("/"+name, func(w http.ResponseWriter, r *http.Request) {
			log.Print(r.Method, " ", name)
			mime := "application/msix"
			if name == "probe.appinstaller" {
				mime = "application/appinstaller"
			}
			w.Header().Set("Content-Type", mime)
			http.ServeFile(w, r, name)
		})
	}
	s := http.Server{Addr: "127.0.0.1:443", Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	log.Fatal(s.ListenAndServeTLS("feed.crt", "feed.key"))
}
