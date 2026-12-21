/* The stage: the first program of an Apptainer sandbox, x86-64 Linux, no libc.
 *
 *   stage [listen CONTROL PORTS] FILTER LIMITS DIRECTORY [NAME=VALUE ...] -- PROGRAM ...
 *   stage listen CONTROL PORTS -- PROGRAM [ARGUMENT ...]
 *
 * With `listen` (Architecture §7, Sandbox backends and stage), for each port of
 * `PORTS` (`PORT,PORT,...`), a TCP socket is bound to that port of 127.0.0.1 and listens, and is passed by `SCM_RIGHTS`, with
 * the one byte `L`, over the inherited Unix socket CONTROL, in the order of PORTS; then
 * CONTROL is closed. A listening socket keeps the network namespace it was made in, so the
 * mediator accepts on it from outside, and no process of the framework stays inside. The
 * second form is bubblewrap's, which loads the filter, sets the limits, the directory and
 * the environment itself: PROGRAM replaces the stage at once, with the environment it has.
 *
 * Apptainer takes no filter and holds no first process, so what bubblewrap does for the
 * framework is done here, inside every namespace, before anything of the component runs:
 *   1. FILTER is an inherited descriptor that holds the seccomp program; it is read to its
 *      end and closed, so it does not reach PROGRAM;
 *   2. LIMITS is `RESOURCE:VALUE,...`: both limits of each resource are set to VALUE.
 *      A lower inherited hard limit prevents startup;
 *   3. the working directory becomes DIRECTORY, and the process leaves the session of the
 *      backend when it can;
 *   4. the environment becomes exactly the NAME=VALUEs: nothing that Apptainer or its shell
 *      set (its own variables, which hold host paths, `PS1`, `PROMPT_COMMAND`, a `TERM` of
 *      the caller) is kept, and a name given twice has its last value;
 *   5. the filter is loaded, with no new privileges, and PROGRAM replaces this process.
 *
 * No process of the stage stays. Every failure writes one line to standard error and ends
 * with status FAILED. With no arguments the stage ends at once with status TRIAL, which is
 * how a backend's availability is found by trying.
 */

#define TRIAL 64
#define FAILED 125

#define SYS_READ 0
#define SYS_WRITE 1
#define SYS_CLOSE 3
#define SYS_SOCKET 41
#define SYS_SENDMSG 46
#define SYS_BIND 49
#define SYS_LISTEN 50
#define SYS_EXECVE 59
#define SYS_CHDIR 80
#define SYS_GETRLIMIT 97
#define SYS_SETSID 112
#define SYS_PRCTL 157
#define SYS_SETRLIMIT 160
#define SYS_EXIT_GROUP 231
#define SYS_SECCOMP 317

#define PR_SET_NO_NEW_PRIVS 38
#define SECCOMP_SET_MODE_FILTER 1

#define AF_INET 2
#define SOCK_STREAM 1
#define SOCK_CLOEXEC 02000000
#define SOL_SOCKET 1
#define SCM_RIGHTS 1
#define BACKLOG 128

#define FILTER_BYTES 32768 /* BPF_MAXINSNS instructions of 8 bytes */
#define VARIABLES 4096

struct limit {
    unsigned long soft;
    unsigned long hard;
};

struct program {
    unsigned short length;
    const void *filter;
};

struct address {
    unsigned short family;
    unsigned short port; /* network order */
    unsigned int host;   /* network order */
    char zero[8];
};

struct piece {
    void *base;
    unsigned long length;
};

struct message {
    void *name;
    unsigned int name_length;
    struct piece *pieces;
    unsigned long piece_count;
    void *control;
    unsigned long control_length;
    int flags;
};

struct rights {
    unsigned long length;
    int level;
    int type;
    int descriptor;
    int padding;
};

static unsigned char filter[FILTER_BYTES];
static char *variables[VARIABLES + 1];

static long call(long number, long a, long b, long c, long d, long e, long f)
{
    register long r10 __asm__("r10") = d;
    register long r8 __asm__("r8") = e;
    register long r9 __asm__("r9") = f;
    long result;
    __asm__ volatile("syscall"
                     : "=a"(result)
                     : "a"(number), "D"(a), "S"(b), "d"(c), "r"(r10), "r"(r8), "r"(r9)
                     : "rcx", "r11", "memory");
    return result;
}

static long length_of(const char *text)
{
    long length = 0;
    while (text[length])
        length++;
    return length;
}

static void say(const char *text)
{
    call(SYS_WRITE, 2, (long)text, length_of(text), 0, 0, 0);
}

static void fail(const char *what, const char *detail)
{
    say("awere stage: ");
    say(what);
    if (detail) {
        say(" ");
        say(detail);
    }
    say("\n");
    call(SYS_EXIT_GROUP, FAILED, 0, 0, 0, 0, 0);
    for (;;)
        ;
}

static const char *number(const char *text, unsigned long *value)
{
    if (*text < '0' || *text > '9')
        fail("a number is expected at", text);
    *value = 0;
    while (*text >= '0' && *text <= '9')
        *value = *value * 10 + (unsigned long)(*text++ - '0');
    return text;
}

static long read_filter(int descriptor)
{
    long held = 0;
    for (;;) {
        long got = call(SYS_READ, descriptor, (long)filter + held, FILTER_BYTES - held,
                        0, 0, 0);
        if (got < 0)
            fail("the filter cannot be read", 0);
        if (got == 0)
            break;
        held += got;
        if (held == FILTER_BYTES)
            fail("the filter is too long", 0);
    }
    if (held == 0 || held % 8)
        fail("the filter is not a program", 0);
    if (call(SYS_CLOSE, descriptor, 0, 0, 0, 0, 0) < 0)
        fail("the filter cannot be closed", 0);
    return held;
}

static void set_limits(const char *text)
{
    while (*text) {
        unsigned long resource, wanted;
        struct limit limit;
        text = number(text, &resource);
        if (*text++ != ':')
            fail("a limit is `RESOURCE:VALUE`", 0);
        text = number(text, &wanted);
        if (*text == ',')
            text++;
        if (call(SYS_GETRLIMIT, (long)resource, (long)&limit, 0, 0, 0, 0) < 0)
            fail("a limit cannot be read", 0);
        if (wanted > limit.hard)
            fail("a hard limit is below the planned limit", 0);
        limit.soft = limit.hard = wanted;
        if (call(SYS_SETRLIMIT, (long)resource, (long)&limit, 0, 0, 0, 0) < 0)
            fail("a limit cannot be set", 0);
    }
}

static int same_name(const char *left, const char *right)
{
    while (*left && *left != '=' && *left == *right) {
        left++;
        right++;
    }
    return *left == '=' && *right == '=';
}

static long set_variable(char *item, long count)
{
    for (long index = 0; index < count; index++) {
        if (same_name(variables[index], item)) {
            variables[index] = item;
            return count;
        }
    }
    if (count == VARIABLES)
        fail("the environment is too long", 0);
    variables[count] = item;
    return count + 1;
}

static int equal(const char *left, const char *right)
{
    while (*left && *left == *right) {
        left++;
        right++;
    }
    return *left == *right;
}

static void send_socket(int control, long sock, char tag)
{
    struct piece piece = {&tag, 1};
    struct rights rights = {20, SOL_SOCKET, SCM_RIGHTS, (int)sock, 0};
    struct message message = {0, 0, &piece, 1, &rights, 24, 0};
    if (call(SYS_SENDMSG, control, (long)&message, 0, 0, 0, 0) != 1)
        fail("a socket cannot be handed over", 0);
    call(SYS_CLOSE, sock, 0, 0, 0, 0, 0);
}

static void hand_over(int control, unsigned long port)
{
    if (port == 0 || port > 65535)
        fail("a port lies in 1 to 65535", 0);
    long listener = call(SYS_SOCKET, AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0, 0, 0, 0);
    if (listener < 0)
        fail("a listener cannot be made", 0);
    struct address address = {AF_INET, (unsigned short)((port >> 8) | (port << 8)),
                              0x0100007f, {0}};
    if (call(SYS_BIND, listener, (long)&address, sizeof address, 0, 0, 0) < 0)
        fail("a port cannot be bound", 0);
    if (call(SYS_LISTEN, listener, BACKLOG, 0, 0, 0, 0) < 0)
        fail("a port cannot listen", 0);
    send_socket(control, listener, 'L');
}

static void hand_over_pool(int control, unsigned long count)
{
    if (count == 0 || count > 65535)
        fail("a pool holds 1 to 65535 sockets", 0);
    for (unsigned long index = 0; index < count; index++) {
        long sock = call(SYS_SOCKET, AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0, 0, 0, 0);
        if (sock < 0)
            fail("a socket of the pool cannot be made", 0);
        send_socket(control, sock, 'S');
    }
}

static void listen_on(const char *control_text, const char *ports)
{
    unsigned long control;
    if (*number(control_text, &control))
        fail("CONTROL is a descriptor number", 0);
    while (*ports && *ports != '+') {
        unsigned long port;
        ports = number(ports, &port);
        if (*ports == ',')
            ports++;
        else if (*ports && *ports != '+')
            fail("PORTS is `PORT,PORT,...[+COUNT]`", 0);
        hand_over((int)control, port);
    }
    if (*ports == '+') {
        unsigned long count;
        if (*number(ports + 1, &count))
            fail("PORTS is `PORT,PORT,...[+COUNT]`", 0);
        hand_over_pool((int)control, count);
    }
    if (call(SYS_CLOSE, (long)control, 0, 0, 0, 0, 0) < 0)
        fail("CONTROL cannot be closed", 0);
}

void stage(long *stack)
{
    long count = stack[0];
    char **arguments = (char **)(stack + 1);
    char **inherited = arguments + count + 1;
    if (count == 1)
        call(SYS_EXIT_GROUP, TRIAL, 0, 0, 0, 0, 0);
    if (equal(arguments[1], "listen")) {
        if (count < 6)
            fail("usage: listen CONTROL PORTS ... -- PROGRAM ...", 0);
        listen_on(arguments[2], arguments[3]);
        arguments += 3;
        count -= 3;
        if (equal(arguments[1], "--")) {
            call(SYS_EXECVE, (long)arguments[2], (long)(arguments + 2), (long)inherited,
                 0, 0, 0);
            fail("the program cannot be run:", arguments[2]);
        }
    }
    if (count < 6)
        fail("usage: FILTER LIMITS DIRECTORY [NAME=VALUE ...] -- PROGRAM ...", 0);
    unsigned long descriptor;
    number(arguments[1], &descriptor);
    long held = read_filter((int)descriptor);
    set_limits(arguments[2]);
    if (call(SYS_CHDIR, (long)arguments[3], 0, 0, 0, 0, 0) < 0)
        fail("the working directory cannot be entered:", arguments[3]);
    call(SYS_SETSID, 0, 0, 0, 0, 0, 0); /* a leader of its group has no terminal either */
    long variable_count = 0;
    long position = 4;
    for (; position < count && !equal(arguments[position], "--"); position++)
        variable_count = set_variable(arguments[position], variable_count);
    if (position + 1 >= count)
        fail("no program is named", 0);
    variables[variable_count] = 0;
    struct program program = {(unsigned short)(held / 8), filter};
    if (call(SYS_PRCTL, PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0, 0) < 0)
        fail("no new privileges cannot be set", 0);
    if (call(SYS_SECCOMP, SECCOMP_SET_MODE_FILTER, 0, (long)&program, 0, 0, 0) < 0)
        fail("the filter cannot be loaded", 0);
    call(SYS_EXECVE, (long)arguments[position + 1], (long)(arguments + position + 1),
         (long)variables, 0, 0, 0);
    fail("the program cannot be run:", arguments[position + 1]);
}

__asm__(".globl _start\n_start:\n mov %rsp,%rdi\n and $-16,%rsp\n call stage\n");
