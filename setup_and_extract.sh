#!/bin/bash
# setup_and_extract.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Packages are only installed when something is missing, so the menu opens
# at once on every later run.
missing_dependency() {
    local tool
    for tool in ffmpeg ffprobe python find tput adb; do
        command -v "$tool" >/dev/null 2>&1 || return 0
    done
    python -c "import cv2, numpy" >/dev/null 2>&1 || return 0
    return 1
}

if missing_dependency; then
    echo "Updating Termux package lists..."
    pkg update -y

    # findutils and ncurses-utils guarantee sorting and the menu, android-tools provides adb for live recording
    echo "Installing dependencies (ffmpeg, python, opencv-python, findutils, ncurses-utils, android-tools)..."
    pkg install -y ffmpeg python opencv-python findutils ncurses-utils android-tools
fi

# Ensure termux has Android storage access
if [ ! -r /storage/emulated/0 ]; then
    echo "================================================================"
    echo " Storage permission required! A popup will appear."
    echo " Please 'Allow' to let Termux find videos on your device."
    echo "================================================================"
    termux-setup-storage
    sleep 3
fi

WORKSPACE_DIR="$HOME/workspace"
FRAMES_DIR="$WORKSPACE_DIR/frames"

mkdir -p "$WORKSPACE_DIR"
mkdir -p "$FRAMES_DIR"
cd "$WORKSPACE_DIR"

# ---------------------------------------------------------
# MAIN MENU AND LIVE SCREEN RECORDING
# ---------------------------------------------------------
TIMELINE_HOME=""
for candidate in "$SCRIPT_DIR" "$WORKSPACE_DIR"; do
    if [ -f "$candidate/screen_timeline/__main__.py" ]; then
        TIMELINE_HOME="$candidate"
        break
    fi
done

screen_timeline() {
    if [ -z "$TIMELINE_HOME" ]; then
        echo "The screen_timeline folder is missing. Unzip full.zip next to this script or into $WORKSPACE_DIR."
        return 1
    fi
    PYTHONPATH="$TIMELINE_HOME${PYTHONPATH:+:$PYTHONPATH}" python -m screen_timeline "$@"
}

toggle_boot_hook() {
    # Through the screen_timeline wrapper: it knows where the package lives,
    # which a bare `python -m` does not after the launcher changed directory.
    if screen_timeline boot-status | grep -q "installed"; then
        if confirm "Remove the boot hook so recording no longer resumes after a reboot"; then
            screen_timeline uninstall-boot
        fi
    else
        if confirm "Install the boot hook so recording resumes after a reboot (needs the Termux:Boot app)"; then
            screen_timeline install-boot
        fi
    fi
}

confirm() {
    read -r -p "$1? [y/N] " answer
    case "$answer" in y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}

live_menu() {
    local choice
    while true; do
        echo ""
        echo "================================================================"
        echo "  Live screen recording"
        echo "================================================================"
        screen_timeline status
        echo ""
        echo "  [1] Start recording"
        echo "  [2] Stop recording"
        echo "  [3] Refresh status"
        echo "  [4] Settings and destinations"
        echo "  [5] Connect ADB to this phone (one-time setup)"
        echo "  [6] Check destinations"
        echo "  [7] Deliver queued files now"
        echo "  [8] Resume after reboot: install/remove the boot hook"
        echo "  [b] Back"
        echo "  [q] Quit"
        read -r -p "Choice: " choice
        case "$choice" in
            1) screen_timeline start ;;
            2) screen_timeline stop ;;
            3|"") ;;
            4) screen_timeline configure ;;
            5) screen_timeline setup-adb ;;
            6) screen_timeline test-destinations ;;
            7) screen_timeline flush ;;
            8) toggle_boot_hook ;;
            b|B) return 0 ;;
            q|Q) echo "Exiting..."; exit 0 ;;
            *) echo "Please enter 1-8, b or q." ;;
        esac
    done
}

while true; do
    echo ""
    echo "What do you want to do?"
    echo "  [1] Work with an existing video (screenshots, shrink, smart timeline)"
    echo "  [2] Live screen recording (start, stop, destinations)"
    echo "  [q] Quit"
    read -r -p "Choice [1]: " main_choice
    main_choice=${main_choice:-1}
    case "$main_choice" in
        1) break ;;
        2) live_menu ;;
        q|Q) echo "Exiting..."; exit 0 ;;
        *) echo "Please enter 1, 2 or q." ;;
    esac
done

echo ""
echo "Scanning entire phone for video files (mp4, m4v, mov, mkv, webm, 3gp, avi) and sorting by newest..."
echo "(This may take a minute depending on storage size)"

# Safely find all mp4s, get their timestamps, sort by newest (-r -n), and handle spaces
files=()
while IFS= read -r -d $'\0'; do
    # Remove the timestamp from the beginning of the string to just get the file path
    filepath="${REPLY#* }"
    files+=("$filepath")
done < <(find "$HOME" /storage/emulated/0 -type f \( -iname "*.mp4" -o -iname "*.m4v" -o -iname "*.mov" -o -iname "*.mkv" -o -iname "*.webm" -o -iname "*.3gp" -o -iname "*.avi" \) -printf '%T@ %p\0' 2>/dev/null | sort -z -r -n)

total=${#files[@]}

if [ $total -eq 0 ]; then
    echo "Error: No video files found anywhere on the device."
    exit 1
fi

# ---------------------------------------------------------
# INTERACTIVE BASH MENU (WITH VIEWPORT SCROLLING)
# ---------------------------------------------------------
selected=0
max_visible=10 # How many items to show on screen at once

# Hide cursor for cleaner menu
tput civis

# Make sure cursor restores if user Ctrl+C exits
trap "tput cnorm; echo; exit" INT TERM EXIT

while true; do
    clear
    echo "================================================================"
    echo "  Select a video to extract ($total found):"
    echo "  [Up/Down] navigate  |  [Enter/Space] select  |  [q] quit"
    echo "================================================================"
    echo ""

    # Calculate Viewport
    start_idx=$(( selected - max_visible / 2 ))
    if (( start_idx < 0 )); then start_idx=0; fi
    end_idx=$(( start_idx + max_visible - 1 ))
    if (( end_idx >= total )); then 
        end_idx=$(( total - 1 ))
        start_idx=$(( end_idx - max_visible + 1 ))
        if (( start_idx < 0 )); then start_idx=0; fi
    fi

    if (( start_idx > 0 )); then echo "      ... (more above)"; fi

    for (( i=start_idx; i<=end_idx; i++ )); do
        full_path="${files[$i]}"
        filename=$(basename "$full_path")
        dirpath=$(dirname "$full_path")
        
        # Truncate long directory paths
        if [ ${#dirpath} -gt 35 ]; then
            dirpath="...${dirpath: -32}"
        fi

        if [ $i -eq $selected ]; then
            echo -e "  > \033[1;32m[ $filename ]\033[0m   \033[90m$dirpath\033[0m"
        else
            echo -e "      $filename     \033[90m$dirpath\033[0m"
        fi
    done

    if (( end_idx < total - 1 )); then echo "      ... (more below)"; fi
    echo ""

    # THE FIX: IFS= prevents Bash from ignoring spacebars.
    IFS= read -rsn1 key

    if [[ $key == $'\x1b' ]]; then
        # A lone ESC must not freeze the menu: without a timeout this read
        # blocks until two unrelated keys arrive.
        read -rsn2 -t 0.05 key2 || true
        if [[ $key2 == "[A" ]]; then
            # Up Arrow
            ((selected--))
            if (( selected < 0 )); then selected=$(( total - 1 )); fi
        elif [[ $key2 == "[B" ]]; then
            # Down Arrow
            ((selected++))
            if (( selected >= total )); then selected=0; fi
        fi
    elif [[ -z "$key" || "$key" == " " ]]; then
        # THE FIX: -z captures "Enter" (empty string), and " " captures Spacebar
        break
    elif [[ "$key" == "q" || "$key" == "Q" ]]; then
        tput cnorm
        trap - INT TERM EXIT
        echo "Exiting..."
        exit 0
    fi
done

# Restore cursor and clear exit traps
tput cnorm
trap - INT TERM EXIT

INPUT_VIDEO="${files[$selected]}"

clear
echo "Selected Video: $INPUT_VIDEO"
echo "----------------------------------------------------------------"

SHRINK_DIR="$WORKSPACE_DIR/shrunk"

require_tools() {
    local tool
    for tool in ffmpeg ffprobe; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            echo "Error: $tool is not installed. Run: pkg install -y ffmpeg"
            return 1
        fi
    done
    if ! ffmpeg -hide_banner -encoders 2>/dev/null | grep -Eq '^[ A-Z.]*[[:space:]]libx265[[:space:]]'; then
        echo "Error: this ffmpeg build has no libx265 encoder. Run: pkg install -y ffmpeg"
        return 1
    fi
    return 0
}

prompt_action() {
    local choice
    while true; do
        echo "What do you want to do with this video?"
        echo "  [1] Extract screenshots"
        echo "  [2] Shrink video size (re-encode to H.265)"
        echo "  [3] Shrink video size, then extract screenshots from the original"
        echo "  [4] Build a smart timeline (one screenshot per screen change, idle time removed)"
        read -r -p "Choice [1]: " choice
        choice=${choice:-1}
        case "$choice" in
            1|2|3|4) ACTION="$choice"; return 0 ;;
            *) echo "Please enter 1, 2, 3 or 4." ;;
        esac
    done
}

prompt_interval_ms() {
    while true; do
        read -r -p "Screenshot interval in milliseconds (default 500 = 2 FPS): " interval_ms
        interval_ms=${interval_ms:-500}
        if [[ "$interval_ms" =~ ^[1-9][0-9]*$ ]]; then return 0; fi
        echo "Please enter a positive whole number of milliseconds."
    done
}

prompt_crf() {
    local choice value
    while true; do
        echo "Shrink quality (x265 CRF: lower = higher quality, bigger file):"
        echo "  [1] CRF 18  visually lossless, size depends on the footage (default)"
        echo "  [2] CRF 22  much smaller, fine detail can soften"
        echo "  [3] Custom  enter 0-51; 0 is mathematically lossless and usually LARGER than the source"
        read -r -p "Choice [1]: " choice
        choice=${choice:-1}
        case "$choice" in
            1) CRF=18; return 0 ;;
            2) CRF=22; return 0 ;;
            3)
                while true; do
                    read -r -p "CRF (0-51): " value
                    if [[ "$value" =~ ^([0-9]|[1-4][0-9]|5[01])$ ]]; then
                        CRF=$value
                        return 0
                    fi
                    echo "Please enter a whole number from 0 to 51."
                done
                ;;
            *) echo "Please enter 1, 2 or 3." ;;
        esac
    done
}

count_streams() {
    local file="$1" selector="$2"
    ffprobe -v error -select_streams "$selector" -show_entries stream=index -of csv=p=0 "$file" 2>/dev/null | grep -c . || true
}

map_source_streams() {
    local src="$1" index codec
    MAP_ARGS=(-map 0:V -map 0:a?)
    TEXT_SUB_COUNT=0
    DROPPED_SUB_COUNT=0
    while IFS=, read -r index codec; do
        [[ -z "$index" ]] && continue
        if [[ "$codec" =~ ^(mov_text|subrip|ass|ssa|webvtt)$ ]]; then
            MAP_ARGS+=(-map "0:$index")
            TEXT_SUB_COUNT=$((TEXT_SUB_COUNT + 1))
        else
            DROPPED_SUB_COUNT=$((DROPPED_SUB_COUNT + 1))
        fi
    done < <(ffprobe -v error -select_streams s -show_entries stream=index,codec_name -of csv=p=0 "$src" 2>/dev/null)
    ATTACHED_PIC_COUNT=$(( $(count_streams "$src" v) - $(count_streams "$src" V) ))
}

audio_codec_option() {
    local src="$1" codecs codec
    codecs=$(ffprobe -v error -select_streams a -show_entries stream=codec_name -of csv=p=0 "$src" 2>/dev/null)
    if [[ -z "$codecs" ]]; then
        echo "none"
        return 0
    fi
    while IFS= read -r codec; do
        case "$codec" in
            aac|mp3|ac3|eac3|alac) ;;
            *) echo "aac"; return 0 ;;
        esac
    done <<< "$codecs"
    echo "copy"
}

human_size() {
    numfmt --to=iec --suffix=B "$1" 2>/dev/null || echo "$1 bytes"
}

verify_shrunk_output() {
    local src="$1" out="$2" src_dur out_dur codec
    local src_video out_video src_audio out_audio out_subs
    src_video=$(count_streams "$src" V)
    out_video=$(count_streams "$out" V)
    if (( out_video != src_video )); then
        echo "Verification failed: video streams $out_video in output, $src_video in source."
        return 1
    fi
    while IFS= read -r codec; do
        if [[ "$codec" != "hevc" ]]; then
            echo "Verification failed: output video stream codec is '$codec', expected hevc."
            return 1
        fi
    done < <(ffprobe -v error -select_streams V -show_entries stream=codec_name -of csv=p=0 "$out" 2>/dev/null)

    src_audio=$(count_streams "$src" a)
    out_audio=$(count_streams "$out" a)
    if (( out_audio != src_audio )); then
        echo "Verification failed: audio streams $out_audio in output, $src_audio in source."
        return 1
    fi

    out_subs=$(count_streams "$out" s)
    if (( out_subs != TEXT_SUB_COUNT )); then
        echo "Verification failed: subtitle streams $out_subs in output, $TEXT_SUB_COUNT expected."
        return 1
    fi

    src_dur=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$src" 2>/dev/null)
    out_dur=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$out" 2>/dev/null)
    if [[ -z "$src_dur" || -z "$out_dur" ]]; then
        echo "Verification failed: could not read durations."
        return 1
    fi
    if ! awk -v a="$src_dur" -v b="$out_dur" 'BEGIN { d = a - b; if (d < 0) d = -d; exit !(d <= 0.5) }'; then
        echo "Verification failed: duration differs by more than 0.5 s (source ${src_dur}s, output ${out_dur}s)."
        return 1
    fi
    return 0
}

shrink_video() {
    local src="$1" crf="$2" base out tmp audio_opt src_bytes free_bytes out_bytes n
    local -a audio_args video_args

    require_tools || return 1

    if (( $(count_streams "$src" V) == 0 )); then
        echo "Error: $src has no video stream to shrink."
        return 1
    fi

    base=$(basename "${src%.*}")
    while [[ "$base" =~ ^(.+)_crf[0-9]+(_[0-9]+)?$ ]]; do base="${BASH_REMATCH[1]}"; done

    mkdir -p "$SHRINK_DIR" || { echo "Error: cannot create $SHRINK_DIR"; return 1; }

    out="$SHRINK_DIR/${base}_crf${crf}.mp4"
    n=2
    while [[ -e "$out" ]]; do
        out="$SHRINK_DIR/${base}_crf${crf}_${n}.mp4"
        n=$((n + 1))
    done
    tmp="${out%.mp4}.partial"

    src_bytes=$(stat -c%s "$src" 2>/dev/null) || { echo "Error: cannot read $src"; return 1; }
    free_bytes=$(df -PB1 "$SHRINK_DIR" | awk 'NR==2 { print $4 }')
    # Lossless output is usually larger than the source, and +faststart
    # rewrites the finished file once more before it is renamed into place,
    # so the peak need is roughly twice the source. Checking for only one
    # copy would let a multi-hour encode die on a full disk at the end.
    if (( free_bytes < src_bytes * 2 )); then
        echo "Error: not enough free space. The encode needs about $(human_size $((src_bytes * 2))) at its peak, have $(human_size "$free_bytes")."
        return 1
    fi

    map_source_streams "$src"
    if (( DROPPED_SUB_COUNT > 0 )); then
        echo "Warning: $DROPPED_SUB_COUNT bitmap subtitle track(s) cannot be stored in MP4 and will be dropped."
    fi
    if (( ATTACHED_PIC_COUNT > 0 )); then
        echo "Warning: embedded cover art ($ATTACHED_PIC_COUNT) is not kept in the shrunk file."
    fi

    audio_opt=$(audio_codec_option "$src")
    case "$audio_opt" in
        copy) audio_args=(-c:a copy) ;;
        aac) audio_args=(-c:a aac -b:a 256k) ;;
        none) audio_args=(-an) ;;
    esac

    video_args=(-c:v libx265 -preset medium -tag:v hvc1)
    if (( crf == 0 )); then
        video_args+=(-x265-params lossless=1)
        echo "Shrinking with H.265 lossless mode (pixel-identical output, audio: $audio_opt)"
    else
        video_args+=(-crf "$crf")
        echo "Shrinking with H.265 CRF $crf (preset medium, audio: $audio_opt)"
    fi
    echo "Source: $(human_size "$src_bytes")  ->  $out"
    echo "Large recordings take a long time on a phone. Keep Termux in the foreground."

    rm -f "$tmp"
    trap 'rm -f "$tmp"; echo; echo "Shrink cancelled."; exit 130' INT TERM

    if ! ffmpeg -hide_banner -loglevel warning -stats -y -i "$src" \
        "${MAP_ARGS[@]}" -map_metadata 0 \
        "${video_args[@]}" "${audio_args[@]}" \
        -c:s mov_text \
        -movflags +faststart \
        -f mp4 "$tmp"; then
        rm -f "$tmp"
        trap - INT TERM
        echo "Error: ffmpeg failed while shrinking."
        return 1
    fi

    trap - INT TERM

    if ! verify_shrunk_output "$src" "$tmp"; then
        rm -f "$tmp"
        return 1
    fi

    mv -n "$tmp" "$out"
    if [[ -e "$tmp" || ! -f "$out" ]]; then
        rm -f "$tmp"
        echo "Error: could not write $out without replacing an existing file."
        return 1
    fi

    out_bytes=$(stat -c%s "$out")
    echo ""
    echo "Shrink complete: $(human_size "$src_bytes") -> $(human_size "$out_bytes")"
    awk -v a="$src_bytes" -v b="$out_bytes" 'BEGIN { printf "Size change: %.1f%% (%s)\n", (1 - b / a) * 100, (b < a ? "smaller" : "NOT smaller than source") }'
    echo "Saved to: $out"
    return 0
}

extract_screenshots() {
    local src="$1" interval="$2"
    # The new frames are extracted into a staging folder and swapped in
    # only after ffmpeg succeeded: wiping the old set first would destroy
    # it when the codec is unsupported, the disk fills mid-run or the user
    # presses Ctrl-C, and the previous extraction would have to be redone
    # from the source video.
    local staging="$FRAMES_DIR.staging.$$"
    rm -rf "$staging"
    mkdir -p "$staging"

    echo "Extracting one frame every ${interval} ms using ffmpeg..."
    if ! ffmpeg -y -i "$src" -vf "fps=1000/${interval}" "$staging/frame_%04d.jpg"; then
        rm -rf "$staging"
        echo "Error: frame extraction failed for $src. The previous frames were kept."
        return 1
    fi

    echo "Swapping the new frames in..."
    rm -rf "$FRAMES_DIR"
    mv "$staging" "$FRAMES_DIR"
}

prompt_action

if [[ "$ACTION" == "4" ]]; then
    screen_timeline import "$INPUT_VIDEO"
    exit $?
fi

if [[ "$ACTION" == "2" || "$ACTION" == "3" ]]; then
    prompt_crf
fi

if [[ "$ACTION" == "1" || "$ACTION" == "3" ]]; then
    prompt_interval_ms
fi

if [[ "$ACTION" == "2" || "$ACTION" == "3" ]]; then
    shrink_video "$INPUT_VIDEO" "$CRF" || exit 1
fi

if [[ "$ACTION" == "1" || "$ACTION" == "3" ]]; then
    extract_screenshots "$INPUT_VIDEO" "$interval_ms" || exit 1
    echo ""
    echo "Frame extraction complete. Frames saved to: $FRAMES_DIR"
    # build_dataset.py looks for its frames next to its own file, so when
    # the package was unzipped somewhere other than the workspace folder,
    # running it from there finds no frames. Copying the runner next to the
    # frames keeps both documented layouts working.
    if [ "$TIMELINE_HOME" != "$WORKSPACE_DIR" ] && [ -f "$TIMELINE_HOME/build_dataset.py" ]; then
        cp "$TIMELINE_HOME/build_dataset.py" "$WORKSPACE_DIR/build_dataset.py"
        echo "You can now run: python $WORKSPACE_DIR/build_dataset.py"
    else
        echo "You can now run: python $TIMELINE_HOME/build_dataset.py"
    fi
fi
