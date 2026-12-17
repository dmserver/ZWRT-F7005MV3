#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <mtd/mtd-user.h>

static int read_exact(int fd, uint8_t *buf, size_t len, off_t off) {
    size_t done = 0;
    while (done < len) {
        ssize_t n = pread(fd, buf + done, len - done, off + (off_t)done);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        done += (size_t)n;
    }
    return 0;
}

static int write_exact(int fd, const uint8_t *buf, size_t len, off_t off) {
    size_t done = 0;
    while (done < len) {
        ssize_t n = pwrite(fd, buf + done, len - done, off + (off_t)done);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        done += (size_t)n;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 5 || strcmp(argv[1], "write") != 0) {
        fprintf(stderr, "Usage: %s write <mtd_dev> <hex_offset> <input_file>\n", argv[0]);
        return 2;
    }
    const char *dev = argv[2];
    uint64_t offset = strtoull(argv[3], NULL, 0);
    const char *inpath = argv[4];

    int infd = open(inpath, O_RDONLY);
    if (infd < 0) { perror("open input"); return 1; }
    struct stat st;
    if (fstat(infd, &st) < 0) { perror("fstat"); return 1; }
    size_t flen = (size_t)st.st_size;

    int fd = open(dev, O_RDWR);
    if (fd < 0) { perror("open mtd"); return 1; }

    struct mtd_info_user mi;
    if (ioctl(fd, MEMGETINFO, &mi) < 0) { perror("MEMGETINFO"); return 1; }

    if (offset % mi.erasesize != 0) {
        fprintf(stderr, "ERROR: offset 0x%llx not aligned to erasesize 0x%x\n",
                (unsigned long long)offset, mi.erasesize);
        return 1;
    }
    if (flen == 0 || (flen % mi.writesize) != 0) {
        fprintf(stderr, "ERROR: file size %zu not aligned to writesize %u\n", flen, mi.writesize);
        return 1;
    }
    size_t erase_len = ((flen + mi.erasesize - 1) / mi.erasesize) * mi.erasesize;
    if (offset + erase_len > mi.size) {
        fprintf(stderr, "ERROR: write range exceeds mtd size (0x%x)\n", mi.size);
        return 1;
    }

    /* 1. Pre-scan all target eraseblocks for bad blocks BEFORE erasing anything */
    for (size_t pos = 0; pos < erase_len; pos += mi.erasesize) {
        loff_t bb = (loff_t)(offset + pos);
        int bad = ioctl(fd, MEMGETBADBLOCK, &bb);
        if (bad < 0) { perror("MEMGETBADBLOCK"); return 1; }
        if (bad > 0) {
            fprintf(stderr, "ERROR: bad block detected at 0x%llx! Aborting before erase.\n",
                    (unsigned long long)bb);
            return 1;
        }
    }

    uint8_t *wbuf = malloc(mi.erasesize);
    uint8_t *rbuf = malloc(mi.erasesize);
    if (!wbuf || !rbuf) { perror("malloc"); return 1; }

    /* 2. Erase, write, and immediately verify block-by-block */
    for (size_t pos = 0; pos < erase_len; pos += mi.erasesize) {
        struct erase_info_user ei;
        ei.start = (uint32_t)(offset + pos);
        ei.length = mi.erasesize;
        if (ioctl(fd, MEMERASE, &ei) < 0) {
            fprintf(stderr, "ERROR: MEMERASE failed at 0x%x: %s\n", ei.start, strerror(errno));
            return 1;
        }

        size_t chunk = (pos + mi.erasesize <= flen) ? mi.erasesize : (flen - pos);
        if (read_exact(infd, wbuf, chunk, (off_t)pos) < 0) {
            perror("read input"); return 1;
        }
        if (write_exact(fd, wbuf, chunk, (off_t)(offset + pos)) < 0) {
            fprintf(stderr, "ERROR: write failed at 0x%llx: %s\n",
                    (unsigned long long)(offset + pos), strerror(errno));
            return 1;
        }
        if (read_exact(fd, rbuf, chunk, (off_t)(offset + pos)) < 0) {
            fprintf(stderr, "ERROR: readback failed at 0x%llx: %s\n",
                    (unsigned long long)(offset + pos), strerror(errno));
            return 1;
        }
        if (memcmp(wbuf, rbuf, chunk) != 0) {
            fprintf(stderr, "ERROR: verify mismatch at 0x%llx!\n",
                    (unsigned long long)(offset + pos));
            return 1;
        }
    }

    fsync(fd);
    close(fd);
    close(infd);
    free(wbuf);
    free(rbuf);
    printf("MTD_FLASH_OK: %zu bytes written & verified on %s @ 0x%llx\n",
           flen, dev, (unsigned long long)offset);
    return 0;
}
