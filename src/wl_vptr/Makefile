CC ?= gcc
CFLAGS := -O2 -Wall -Wextra -std=c99 -D_POSIX_C_SOURCE=200809L -D_DEFAULT_SOURCE $(shell pkg-config --cflags wayland-client) -Ibuild
LDFLAGS := $(shell pkg-config --libs wayland-client)

PROTO_XML := ../../protocols/wlr-virtual-pointer-unstable-v1.xml
PROTO_H := build/wlr-virtual-pointer-unstable-v1-client-protocol.h
PROTO_C := build/wlr-virtual-pointer-unstable-v1-protocol.c
TARGET := ../../bin/wl-vptr

.PHONY: all clean

all: $(TARGET)

build:
	mkdir -p build

../../bin:
	mkdir -p ../../bin

$(PROTO_H): $(PROTO_XML) | build
	wayland-scanner client-header $< $@

$(PROTO_C): $(PROTO_XML) | build
	wayland-scanner private-code $< $@

$(TARGET): main.c $(PROTO_C) $(PROTO_H) | ../../bin
	$(CC) $(CFLAGS) main.c $(PROTO_C) -o $@ $(LDFLAGS)

clean:
	rm -rf build $(TARGET)
