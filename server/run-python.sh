#!/bin/sh
# Some Homebrew Python builds on macOS need Homebrew's Expat for pyexpat.
if [ "$(uname -s)" = Darwin ] && ! .venv/bin/python -c 'import pyexpat' 2>/dev/null; then
  for expat_lib in /opt/homebrew/opt/expat/lib /usr/local/opt/expat/lib; do
    if [ -f "$expat_lib/libexpat.1.dylib" ]; then
      export DYLD_LIBRARY_PATH="$expat_lib${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
      break
    fi
  done
fi
exec .venv/bin/python "$@"
