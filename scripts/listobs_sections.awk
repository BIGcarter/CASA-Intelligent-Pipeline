# Run with awk -f listobs_sections.awk report.listobs [other.listobs ...].
FNR == 1 {
    section = 0
    printf "\n== %s ==\n", FILENAME
}

/^[[:space:]]*(Fields|Spectral Windows)[[:space:]]*:/ {
    section = 1
    print
    next
}

/^[[:space:]]*[[:alpha:]][^:]*:/ || /^[[:space:]]*[-=]+[[:space:]]*$/ {
    section = 0
}

section { print }
