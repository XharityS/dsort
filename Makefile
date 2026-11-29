PREFIX ?= $(HOME)/.local
BINDIR ?= $(PREFIX)/bin
CONFDIR ?= $(or $(XDG_CONFIG_HOME),$(HOME)/.config)/dsort

.PHONY: all test clean install uninstall
all: dsort

dsort: dsort.py
	install -m 755 $< $@

test: dsort
	python3 -m unittest discover -s tests -v

install: dsort
	install -Dm755 dsort "$(DESTDIR)$(BINDIR)/dsort"
	install -d "$(DESTDIR)$(CONFDIR)"
	cp -n config.toml "$(DESTDIR)$(CONFDIR)/config.toml"

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/dsort"

clean:
	rm -f dsort
