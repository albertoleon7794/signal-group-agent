# Sourced by session/launch.sh and worker/start.sh: create the agents' notes folder (config.json
# "notes_dir"). When SAS_BOT_GROUP names a group it is given that group and mode 2775, so another
# user can read and tidy it; otherwise it is left as created.
make_bot_dir() {  # make_bot_dir <dir>
  local d=$1 grp=${SAS_BOT_GROUP:-}
  if [ -L "$d" ]; then echo "$d is a symlink; it must be a real directory" >&2; return 1; fi
  if [ ! -d "$d" ]; then
    mkdir -p "$d" || { echo "cannot create $d" >&2; return 1; }
  fi
  if [ -z "$grp" ]; then
    :
  elif [ -O "$d" ]; then        # only the owner can change its group and mode
    chgrp "$grp" "$d" 2>/dev/null || echo "WARNING: could not set group $grp on $d" >&2
    chmod 2775 "$d"
  elif [ ! -w "$d" ]; then
    echo "WARNING: $d is not writable by $(id -un); ask its owner to make it group-writable ($grp)" >&2
  fi
}
