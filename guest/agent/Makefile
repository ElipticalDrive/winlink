CC      = x86_64-w64-mingw32-gcc
CFLAGS  = -O2 -Wall -municode -mwindows -static -DUNICODE -D_UNICODE -D_WIN32_WINNT=0x0A00 -D__USE_MINGW_ANSI_STDIO=1
LDLIBS  = -lws2_32 -lwtsapi32 -ldwmapi -lshell32 -luser32 -ladvapi32 -lole32 -loleaut32 -lshlwapi -luuid
BUILD   = ../build
SRCS    = $(wildcard *.c)

all: $(BUILD)/winlink-agent.exe $(BUILD)/apps.ps1

$(BUILD)/winlink-agent.exe: $(SRCS)
	mkdir -p $(BUILD)
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDLIBS)
	x86_64-w64-mingw32-strip $@

$(BUILD)/apps.ps1: ../apps.ps1
	mkdir -p $(BUILD)
	cp $< $@

clean:
	rm -f $(BUILD)/winlink-agent.exe $(BUILD)/apps.ps1
.PHONY: all clean
