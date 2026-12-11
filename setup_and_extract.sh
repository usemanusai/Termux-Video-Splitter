#!/bin/bash
# setup_and_extract.sh

echo "Updating Termux package lists..."
pkg update -y

# Added findutils and ncurses-utils to guarantee sorting and UI work properly
echo "Installing dependencies (ffmpeg, python, opencv-python, findutils, ncurses-utils)..."
pkg install -y ffmpeg python opencv-python findutils ncurses-utils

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

echo ""
echo "Scanning entire phone for .mp4 files and sorting by newest..."
echo "(This may take a minute depending on storage size)"

# Safely find all mp4s, get their timestamps, sort by newest (-r -n), and handle spaces
files=()
while IFS= read -r -d $'\0'; do
    # Remove the timestamp from the beginning of the string to just get the file path
    filepath="${REPLY#* }"
    files+=("$filepath")
done < <(find "$HOME" /storage/emulated/0 -type f -iname "*.mp4" -printf '%T@ %p\0' 2>/dev/null | sort -z -r -n)

total=${#files[@]}

if [ $total -eq 0 ]; then
    echo "Error: No .mp4 files found anywhere on the device."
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
        read -rsn2 key2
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

# ---------------------------------------------------------
# FRAME EXTRACTION
# ---------------------------------------------------------
while true; do
    read -r -p "Screenshot interval in milliseconds (default 500 = 2 FPS): " interval_ms
    interval_ms=${interval_ms:-500}
    if [[ "$interval_ms" =~ ^[1-9][0-9]*$ ]]; then break; fi
    echo "Please enter a positive whole number of milliseconds."
done

echo "Clearing old frames..."
rm -f "$FRAMES_DIR"/*.jpg

echo "Extracting one frame every ${interval_ms} ms using ffmpeg..."
ffmpeg -y -i "$INPUT_VIDEO" -vf "fps=1000/${interval_ms}" "$FRAMES_DIR/frame_%04d.jpg"

echo ""
echo "Frame extraction complete. Frames saved to: $FRAMES_DIR"
echo "You can now run: python build_dataset.py"
