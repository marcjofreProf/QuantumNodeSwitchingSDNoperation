/* Runs a rate pattern on the TTL lines of the optical switch.
 *
 * Every change is scheduled at an absolute time of CLOCK_REALTIME, so the
 * pattern follows the system clock (NTP today, PTP with phc2sys later).
 *
 * Usage:  rate_pattern_runner <min_slot_ns> <address> <enable|-> <marker|->
 *   address: gpiochip name and lines, bit 0 first, e.g. gpiochip2:4,5
 *   enable, marker: one line, e.g. gpiochip1:13
 *
 * Commands on stdin, one reply line on stdout for each:
 *   PATTERN <start_ns> <n> <level> <slot_ns> ...   start_ns = 0: next period
 *       -> OK <start_ns>  or  ERROR <reason>
 *   STATUS
 *       -> <running> <start_ns> <changes> <mean_late_ns> <max_late_ns> <missed>
 * The pattern stops when stdin is closed.
 *
 * Build:  gcc -O2 -o rate_pattern_runner rate_pattern_runner.c -lgpiod -lpthread
 */
#include <errno.h>
#include <gpiod.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>

#define MAX_SLOTS 256
#define NS 1000000000LL
#define START_MARGIN_NS 5000000LL /* earliest start after reception */
#define MARKER_NS 20000LL         /* width of the marker pulse */

struct pattern {
    int n;
    int level[MAX_SLOTS];
    int64_t offset[MAX_SLOTS + 1]; /* start of each slot, offset[n] = period */
    int64_t start;
};

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t wake = PTHREAD_COND_INITIALIZER;
static struct pattern current, pending;
static int has_current, has_pending;
static int64_t base; /* start of the running period */
static int64_t late_sum, late_max, changes, missed;
static int64_t min_slot;

static struct gpiod_line_bulk address = GPIOD_LINE_BULK_INITIALIZER;
static struct gpiod_line *enable, *marker;

static int64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    return t.tv_sec * NS + t.tv_nsec;
}

static void set_level(int level)
{
    int values[GPIOD_LINE_BULK_MAX_LINES];
    for (unsigned i = 0; i < gpiod_line_bulk_num_lines(&address); i++)
        values[i] = (level >> i) & 1;
    gpiod_line_set_value_bulk(&address, values);
}

static void *run(void *unused)
{
    int k = 0;
    int64_t edge = 0; /* end of the running slot */

    (void)unused;
    pthread_mutex_lock(&lock);
    for (;;) {
        int start_new = 0;
        int64_t next;

        if (!has_current && !has_pending) {
            pthread_cond_wait(&wake, &lock);
            continue;
        }
        next = edge;
        /* The last slot is extended rather than followed by a too short one. */
        if (has_pending && (!has_current || edge + min_slot > pending.start)) {
            next = pending.start;
            start_new = 1;
        }
        if (now_ns() < next) {
            struct timespec t = {next / NS, next % NS};
            if (pthread_cond_timedwait(&wake, &lock, &t) != ETIMEDOUT)
                continue; /* a new pattern has arrived */
            if (now_ns() < next)
                continue;
        }

        if (start_new) {
            current = pending;
            has_current = 1;
            has_pending = 0;
            base = current.start;
            k = 0;
            late_sum = late_max = changes = missed = 0;
        } else if (++k == current.n) {
            k = 0;
            base += current.offset[current.n];
        }

        int64_t now = now_ns();
        if (now >= base + current.offset[k + 1]) {
            /* A whole slot was lost: return to the scheduled position. */
            int64_t period = current.offset[current.n];
            base += (now - base) / period * period;
            for (k = 0; now >= base + current.offset[k + 1]; k++)
                ;
            missed++;
        }
        set_level(current.level[k]);
        now = now_ns();
        if (k == 0 && marker) {
            gpiod_line_set_value(marker, 1);
            while (now_ns() < now + MARKER_NS)
                ;
            gpiod_line_set_value(marker, 0);
        }
        int64_t late = now - (base + current.offset[k]);
        late_sum += late;
        if (late > late_max)
            late_max = late;
        changes++;
        edge = base + current.offset[k + 1];
    }
    return NULL;
}

static void command_pattern(char *args)
{
    struct pattern p;
    char *save, *t = strtok_r(args, " \n", &save);

    p.start = t ? strtoll(t, NULL, 10) : -1;
    t = strtok_r(NULL, " \n", &save);
    p.n = t ? atoi(t) : 0;
    if (p.start < 0 || p.n < 1 || p.n > MAX_SLOTS) {
        printf("ERROR bad pattern\n");
        return;
    }
    p.offset[0] = 0;
    for (int i = 0; i < p.n; i++) {
        char *level = strtok_r(NULL, " \n", &save);
        char *slot = strtok_r(NULL, " \n", &save);
        if (!level || !slot || strtoll(slot, NULL, 10) < min_slot) {
            printf("ERROR slot missing or too short\n");
            return;
        }
        p.level[i] = atoi(level);
        p.offset[i + 1] = p.offset[i] + strtoll(slot, NULL, 10);
    }

    pthread_mutex_lock(&lock);
    int64_t earliest = now_ns() + START_MARGIN_NS;
    if (p.start == 0) {
        p.start = earliest;
        if (has_current && base < earliest) {
            int64_t period = current.offset[current.n];
            p.start = base + ((earliest - base) / period + 1) * period;
        }
    } else if (p.start < earliest) {
        pthread_mutex_unlock(&lock);
        printf("ERROR start time is %lld ns too early\n",
               (long long)(earliest - p.start));
        return;
    }
    pending = p;
    has_pending = 1;
    pthread_cond_signal(&wake);
    pthread_mutex_unlock(&lock);
    printf("OK %lld\n", (long long)p.start);
}

static void command_status(void)
{
    pthread_mutex_lock(&lock);
    printf("%d %lld %lld %lld %lld %lld\n", has_current,
           (long long)(has_current ? current.start : 0), (long long)changes,
           (long long)(changes ? late_sum / changes : 0),
           (long long)late_max, (long long)missed);
    pthread_mutex_unlock(&lock);
}

/* Adds the lines of "chip:line,line" to a bulk and requests them as outputs. */
static void open_lines(char *spec, struct gpiod_line_bulk *bulk)
{
    char *colon = strchr(spec, ':');
    struct gpiod_chip *chip;

    if (!colon)
        goto fail;
    *colon = '\0';
    chip = gpiod_chip_open_by_name(spec);
    if (!chip)
        goto fail;
    for (char *t = strtok(colon + 1, ","); t; t = strtok(NULL, ",")) {
        struct gpiod_line *line = gpiod_chip_get_line(chip, atoi(t));
        if (!line)
            goto fail;
        gpiod_line_bulk_add(bulk, line);
    }
    int values[GPIOD_LINE_BULK_MAX_LINES] = {0};
    if (gpiod_line_request_bulk_output(bulk, "rate_pattern", values) == 0)
        return;
fail:
    printf("ERROR cannot open lines of %s: %s\n", spec, strerror(errno));
    fflush(stdout);
    exit(1);
}

static struct gpiod_line *open_line(char *spec)
{
    struct gpiod_line_bulk bulk = GPIOD_LINE_BULK_INITIALIZER;
    if (strcmp(spec, "-") == 0)
        return NULL;
    open_lines(spec, &bulk);
    return gpiod_line_bulk_get_line(&bulk, 0);
}

int main(int argc, char **argv)
{
    static char line[16384];
    struct sched_param priority = {.sched_priority = 50};
    pthread_t thread;

    if (argc != 5) {
        fprintf(stderr, "usage: %s <min_slot_ns> <address> <enable|-> <marker|->\n",
                argv[0]);
        return 1;
    }
    min_slot = strtoll(argv[1], NULL, 10);
    open_lines(argv[2], &address);
    enable = open_line(argv[3]);
    marker = open_line(argv[4]);
    if (enable)
        gpiod_line_set_value(enable, 1);

    if (pthread_create(&thread, NULL, run, NULL) != 0) {
        printf("ERROR cannot start the pattern thread\n");
        return 1;
    }
    if (mlockall(MCL_CURRENT | MCL_FUTURE) != 0 ||
        pthread_setschedparam(thread, SCHED_FIFO, &priority) != 0)
        fprintf(stderr, "rate_pattern_runner: no real-time priority, see setcap\n");

    printf("READY\n");
    fflush(stdout);
    while (fgets(line, sizeof line, stdin)) {
        if (strncmp(line, "PATTERN ", 8) == 0)
            command_pattern(line + 8);
        else if (strncmp(line, "STATUS", 6) == 0)
            command_status();
        else
            printf("ERROR unknown command\n");
        fflush(stdout);
    }
    return 0;
}
