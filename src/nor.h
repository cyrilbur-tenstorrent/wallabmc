/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __NOR_H__
#define __NOR_H__

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum nor_state {
	NOR_IDLE, NOR_STARTING, NOR_WRITING, NOR_HOLDING
};

/* The flash and its latest job, whoever started that */
struct nor_status {
	const char *name;	/* flash label */
	enum nor_state state;
	const char *state_name;	/* "idle", "starting", "writing", "holding" */
	bool stalled;		/* a job runs and has not moved for 15 s */
	int result;		/* last job: 1 none yet or still running, 0 ok, -errno */
	const char *error;	/* static text when result < 0, else NULL */
	uint32_t size;		/* image bytes of the job, 0 for a probe or a hold */
	uint32_t done;		/* bytes of it in the sectors that are finished */
	uint32_t flash_size;	/* bytes, as the last probe or write found it */
	uint32_t crc32;		/* IEEE CRC-32 of the image, once the flash has it */
	uint32_t offset;	/* where in the flash the job's image goes */
	uint8_t id[3];		/* JEDEC ID as the last probe or write read it */
	bool have_id;		/* and whether the driver gave one */
	uint32_t written;	/* sectors the job had to write */
	uint32_t unchanged;	/* sectors that held the image's bytes already */
	bool hold;		/* the job is, or was, a hold */
};

#ifdef CONFIG_APP_NOR
int nor_init(void);
/*
 * Start a write of size bytes at offset, which the caller then brings
 * with nor_write_data(). Returns at once: -EALREADY a job is running,
 * here or in another borrower of host hardware, -EBUSY a host power
 * operation is in progress, -EPERM the host is not off, -EINVAL size is
 * 0, -ENODEV nor_init() failed. Flash errors come later, from
 * nor_write_data() and in nor_get_status().
 */
int nor_write_start(uint32_t size, uint32_t offset);
/*
 * The next len bytes of the image, from the thread that started the
 * write. Sleeps while the flash is busy with what it has, for five
 * seconds at most. Returns 0 when more is wanted and 1 when that was the
 * end of the image and the flash has all of it: the job is over.
 * -EINPROGRESS: that was the end of the image, and the flash has not
 * finished with it in time; the job goes on, and nor_get_status() says
 * how it ends. Otherwise the write has failed or failed to take the
 * data: -EIO the job has ended, and nor_get_status() says with what,
 * -ETIMEDOUT the flash did not make room in time, -EMSGSIZE these are
 * more bytes than the image has left, and none of them was taken,
 * -EPIPE no write is there to take them.
 */
int nor_write_data(const uint8_t *data, size_t len);
/*
 * No more data comes: a write that has not had all of its image ends
 * with "upload ended early". The caller says so whenever it stops short,
 * and may do when it does not.
 */
void nor_write_end(void);
/*
 * Where the write that takes data stands, for a sender that brings the
 * image in more than one go: its size, its offset in the flash, and
 * the place in the image of the next byte that it takes. -EPIPE: no
 * write takes data, or the one that is there has all of its image.
 */
int nor_write_next(uint32_t *size, uint32_t *offset, uint32_t *next);
/*
 * Start a job that takes the flash and reads its ID, and writes nothing.
 * Returns at once as nor_write_start() does, -EINVAL apart.
 */
int nor_probe_start(void);
/*
 * Start a job that takes the flash's mux for seconds (1 to 600) and
 * leaves the flash alone, for a meter or a scope. Returns at once as
 * nor_probe_start() does, and -EINVAL for other seconds.
 */
int nor_hold_start(unsigned int seconds);
void nor_abort(void);
void nor_get_status(struct nor_status *st);	/* lock-free */
#else
static inline int nor_init(void) { return 0; }
#endif

#endif
