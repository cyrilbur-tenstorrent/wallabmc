/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Write an image to the flash in the wallabmc,nor node: the host's boot
 * flash, which a board mux lends to the BMC. A write is started with
 * the image's size and offset, and the thread that started it then
 * brings the image piece by piece. The nor thread is the only one that
 * touches the flash or the board mux: it takes the flash, which the
 * host must not be using, for the length of one job and refuses host
 * power on meanwhile.
 *
 * The flash is written a 4 KiB sector at a time, as the image arrives.
 * A sector that already holds its bytes is left alone, a sector is
 * erased only if a bit has to go back to 1, and what was written is
 * read back: the flash driver reports neither a failed erase nor a
 * flash that is write-protected. Only the image's bytes change.
 */
#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_nor, LOG_LEVEL_INF);

#include <zephyr/device.h>
#include <zephyr/drivers/flash.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/shell/shell.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/util.h>
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "main.h"
#include "power.h"
#include "nor.h"

#define NOR_MAX_SELECT	4
#define NOR_SECTOR	CONFIG_APP_NOR_SECTOR_SIZE	/* what the flash erases */
#define NOR_PAGE	256				/* what it programs */
#define NOR_PAGES	(NOR_SECTOR / NOR_PAGE)
#define NOR_UPLOAD_S	60	/* a write that gets no data */
#define NOR_ROOM_MS	5000	/* a sender that gets no room */
#define NOR_STALL_MS	15000
#define NOR_HOLD_MAX_S	600	/* the longest "nor hold" */
#define NOR_PRIO	K_LOWEST_APPLICATION_THREAD_PRIO

#define NOR_NODE DT_INST(0, wallabmc_nor)

BUILD_ASSERT(DT_NUM_INST_STATUS_OKAY(wallabmc_nor) == 1,
	     "one wallabmc,nor only");
BUILD_ASSERT(DT_NODE_HAS_STATUS_OKAY(DT_PHANDLE(NOR_NODE, flash)),
	     "the nor flash is not enabled");
BUILD_ASSERT(DT_PROP_LEN_OR(NOR_NODE, select, 0) <= NOR_MAX_SELECT,
	     "too many select lines");
BUILD_ASSERT(!DT_NODE_HAS_PROP(NOR_NODE, select) ||
	     DT_NODE_HAS_PROP(NOR_NODE, select_mcu),
	     "select needs select-mcu");
/* nor_sector() has one bit of a word for each page */
BUILD_ASSERT(NOR_SECTOR % NOR_PAGE == 0 && NOR_PAGES >= 1 && NOR_PAGES <= 32,
	     "APP_NOR_SECTOR_SIZE must be a multiple of 256, 8192 at most");
/* The hardware handler returns 0 for an error, which reads as a CRC here */
BUILD_ASSERT(!IS_ENABLED(CONFIG_CRC_HW_HANDLER),
	     "the boot flash writer needs the software CRC-32: CONFIG_CRC_HW_HANDLER=n");

struct nor_flash {
	const char *name;
	const struct device *dev;
	struct gpio_dt_spec enable;		/* port NULL without the line */
	struct gpio_dt_spec select[NOR_MAX_SELECT];
	uint8_t nselect;
	uint8_t select_mcu;
	int8_t select_idle;			/* -1 leaves the lines as inputs */
};

#define NODE_NAME(node) DT_PROP_OR(node, label, DT_NODE_FULL_NAME(node))
#define NOR_GPIO_OR(node, prop)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, prop),				\
		    (GPIO_DT_SPEC_GET(DT_PHANDLE(node, prop), gpios)), ({ 0 }))
#define NOR_SELECT(node, prop, idx)						\
	GPIO_DT_SPEC_GET(DT_PHANDLE_BY_IDX(node, prop, idx), gpios),
#define NOR_SELECTS(node)							\
	COND_CODE_1(DT_NODE_HAS_PROP(node, select),				\
		    (DT_FOREACH_PROP_ELEM(node, select, NOR_SELECT)), ())

static const struct nor_flash nor = {
	.name = NODE_NAME(NOR_NODE),
	.dev = DEVICE_DT_GET(DT_PHANDLE(NOR_NODE, flash)),
	.enable = NOR_GPIO_OR(NOR_NODE, enable),
	.select = { NOR_SELECTS(NOR_NODE) },
	.nselect = DT_PROP_LEN_OR(NOR_NODE, select, 0),
	.select_mcu = DT_PROP_OR(NOR_NODE, select_mcu, 0),
	.select_idle = DT_PROP_OR(NOR_NODE, select_idle, -1),
};

/*
 * nor_buf is the only copy of the image data: the sector that is
 * filling. Where the devicetree has a DTCM it is kept there: on the
 * STM32F7 boards that memory, beside the main RAM, holds only the
 * Ethernet driver's buffers, and the Atlantis SLT image has little of
 * its main RAM left.
 */
#if DT_NODE_HAS_STATUS_OKAY(DT_CHOSEN(zephyr_dtcm))
#define NOR_BUF_SECTION __dtcm_bss_section
#else
#define NOR_BUF_SECTION
#endif
static uint8_t nor_buf[NOR_SECTOR] NOR_BUF_SECTION;
static uint8_t nor_page[NOR_PAGE];	/* what the flash holds, a page at a time */

/* Written by the caller that starts a job, read by the nor thread */
static struct {
	uint32_t offset;
	uint32_t size;
	bool probe;
	uint16_t hold;		/* seconds to hold the mux and leave the flash alone */
} job;

static bool nor_ready;	/* nor_init() succeeded: a thread runs the jobs */
static atomic_t nor_state = ATOMIC_INIT(NOR_IDLE);
static atomic_t nor_abort_req;
static atomic_t nor_alive;	/* k_uptime_get_32() when the nor thread last ran */
static int nor_result = 1;
static const char *nor_error;
static uint32_t nor_done;
static uint32_t nor_written;
static uint32_t nor_unchanged;
static uint32_t nor_crc;
static uint32_t nor_flash_size;
static uint8_t nor_id[3];
static bool nor_have_id;

static K_SEM_DEFINE(nor_wake, 0, 1);
static struct k_thread nor_thread;
static K_THREAD_STACK_DEFINE(nor_stack, CONFIG_APP_NOR_STACK_SIZE);

/*
 * The image comes in pieces from the thread that started the write,
 * straight into nor_buf: the nor thread says where it wants bytes and
 * how many, and sleeps until it has them, and the sender sleeps while
 * the flash is busy with the sector before. So the sender is held up
 * for as long as a sector takes, and the image is not copied twice.
 */
static struct {
	uint8_t *buf;		/* where in nor_buf the nor thread wants bytes, */
	size_t want;		/* how many of them it waits for, */
	size_t have;		/* of which the sender has brought these */
	uint32_t left;		/* bytes of the image the sender still owes */
	uint32_t stamp;		/* k_uptime_get_32() of the last piece */
	bool open;		/* a write takes data, or is about to */
	bool end;		/* the sender has no more */
	int ret;		/* once it takes none: how the write went, 1 for none */
} nor_in = { .ret = 1 };

static K_MUTEX_DEFINE(nor_in_lock);
static K_CONDVAR_DEFINE(nor_in_cond);

/*
 * Point the mux at the MCU (value = select_mcu) or back to its idle
 * source; a negative value leaves the lines as inputs.
 */
static void nor_select(int value)
{
	for (int i = 0; i < nor.nselect; i++) {
		gpio_flags_t flags = GPIO_INPUT;

		if (value >= 0) {
			flags = (value >> i) & 1 ? GPIO_OUTPUT_ACTIVE :
						   GPIO_OUTPUT_INACTIVE;
		}
		gpio_pin_configure_dt(&nor.select[i], flags);
	}
}

/*
 * Disconnect the mux while the select lines change so the bus is never
 * split. A millisecond each way is far more than a mux needs, and what
 * a scope needs to show it.
 */
static void nor_mux(int value)
{
	if (nor.enable.port != NULL) {
		gpio_pin_set_dt(&nor.enable, 0);
		k_msleep(1);
	}
	nor_select(value);
	if (nor.enable.port != NULL) {
		k_msleep(1);
		gpio_pin_set_dt(&nor.enable, 1);
	}
	k_msleep(1);
}

/*
 * Note that the nor thread is running, which it does before every call
 * that can block for long. Returns true when it has been asked to stop.
 */
static bool nor_tick(void)
{
	atomic_set(&nor_alive, k_uptime_get_32());

	return atomic_get(&nor_abort_req) != 0;
}

static int nor_read(uint32_t off, uint8_t *buf, size_t len, const char **error)
{
	nor_tick();
	if (flash_read(nor.dev, off, buf, len) != 0) {
		LOG_ERR("%s: read at 0x%x failed", nor.name, off);
		*error = "read failed";
		return -EIO;
	}

	return 0;
}

static bool nor_blank(const uint8_t *buf, size_t len)
{
	for (size_t i = 0; i < len; i++) {
		if (buf[i] != 0xff) {
			return false;
		}
	}

	return true;
}

/*
 * Make the sector at off hold what nor_buf has: the image's n bytes from
 * skip on, and around them what the flash holds now. Returns 1 if the
 * sector was written and 0 if it held the image's bytes already.
 */
static int nor_sector(uint32_t off, size_t skip, size_t n, const char **error)
{
	uint32_t differ = 0;	/* one bit for each page that has to change */
	bool erase = false;
	int ret;

	/* Around the image's bytes the sector keeps what the flash holds */
	if (skip > 0) {
		ret = nor_read(off, nor_buf, skip, error);
		if (ret < 0) {
			return ret;
		}
	}
	if (skip + n < NOR_SECTOR) {
		ret = nor_read(off + skip + n, nor_buf + skip + n,
			       NOR_SECTOR - skip - n, error);
		if (ret < 0) {
			return ret;
		}
	}

	/* Only a page that differs is written, and only a 0 that must be 1 erases */
	for (int p = 0; p < NOR_PAGES; p++) {
		const uint8_t *new = nor_buf + p * NOR_PAGE;

		ret = nor_read(off + p * NOR_PAGE, nor_page, NOR_PAGE, error);
		if (ret < 0) {
			return ret;
		}
		if (memcmp(nor_page, new, NOR_PAGE) == 0) {
			continue;
		}

		differ |= BIT(p);
		for (int i = 0; i < NOR_PAGE; i++) {
			size_t at = p * NOR_PAGE + i;

			/* A byte that is not the image's differs only if a read went wrong */
			if ((at < skip || at >= skip + n) && nor_page[i] != new[i]) {
				LOG_ERR("%s: two reads of 0x%x differ", nor.name,
					off + (uint32_t)at);
				*error = "unstable read";
				return -EIO;
			}
			if ((nor_page[i] & new[i]) != new[i]) {
				erase = true;
			}
		}
	}
	if (differ == 0) {
		return 0;
	}

	if (erase) {
		nor_tick();
		if (flash_erase(nor.dev, off, NOR_SECTOR) != 0) {
			LOG_ERR("%s: erase at 0x%x failed", nor.name, off);
			*error = "erase failed";
			return -EIO;
		}

		/* Every page is blank now, and one that is to be blank is done */
		differ = 0;
		for (int p = 0; p < NOR_PAGES; p++) {
			if (!nor_blank(nor_buf + p * NOR_PAGE, NOR_PAGE)) {
				differ |= BIT(p);
			}
		}
	}

	for (int p = 0; p < NOR_PAGES; p++) {
		if ((differ & BIT(p)) == 0) {
			continue;
		}

		nor_tick();
		if (flash_write(nor.dev, off + p * NOR_PAGE, nor_buf + p * NOR_PAGE,
				NOR_PAGE) != 0) {
			LOG_ERR("%s: write at 0x%x failed", nor.name,
				off + p * NOR_PAGE);
			*error = "write failed";
			return -EIO;
		}
	}

	/* The driver reports neither a failed erase nor a protected flash */
	for (int p = 0; p < NOR_PAGES; p++) {
		ret = nor_read(off + p * NOR_PAGE, nor_page, NOR_PAGE, error);
		if (ret < 0) {
			return ret;
		}
		if (memcmp(nor_page, nor_buf + p * NOR_PAGE, NOR_PAGE) != 0) {
			LOG_ERR("%s: verify mismatch at 0x%x", nor.name,
				off + p * NOR_PAGE);
			*error = "verify mismatch";
			return -EILSEQ;
		}
	}

	return 1;
}

/*
 * Wait until the sender has brought the next len bytes of the image to
 * buf, in 1 s steps so an abort is seen
 */
static int nor_fill(uint8_t *buf, size_t len, const char **error)
{
	int ret = 0;

	k_mutex_lock(&nor_in_lock, K_FOREVER);
	nor_in.buf = buf;
	nor_in.have = 0;
	nor_in.want = len;
	nor_in.stamp = k_uptime_get_32();
	k_condvar_broadcast(&nor_in_cond);

	while (nor_in.have < len) {
		if (nor_tick()) {
			*error = "aborted";
			ret = -ECANCELED;
		} else if (nor_in.end) {
			*error = "upload ended early";
			ret = -ECONNRESET;
		} else if (k_uptime_get_32() - nor_in.stamp > NOR_UPLOAD_S * MSEC_PER_SEC) {
			*error = "upload stalled";
			ret = -ETIMEDOUT;
		}
		if (ret < 0) {
			break;
		}
		k_condvar_wait(&nor_in_cond, &nor_in_lock, K_SECONDS(1));
	}

	/* Nothing more goes into nor_buf until the next call */
	nor_in.want = 0;
	nor_in.have = 0;
	k_mutex_unlock(&nor_in_lock);

	return ret;
}

/*
 * The write takes no more data: wake a sender that waits to know how it
 * went, with the job in the state it is to find, which is the idle one
 * for a job that is over
 */
static void nor_in_close(int ret, enum nor_state state)
{
	k_mutex_lock(&nor_in_lock, K_FOREVER);
	atomic_set(&nor_state, state);
	if (nor_in.open) {
		nor_in.open = false;
		nor_in.ret = ret;
		k_condvar_broadcast(&nor_in_cond);
	}
	k_mutex_unlock(&nor_in_lock);
}

int nor_write_data(const uint8_t *data, size_t len)
{
	/* One limit for the call, however often it has to wait */
	k_timepoint_t end = sys_timepoint_calc(K_MSEC(NOR_ROOM_MS));
	int ret = 0;

	k_mutex_lock(&nor_in_lock, K_FOREVER);
	if (nor_in.open && len > nor_in.left) {
		/* Not the image that was announced: none of it is taken */
		k_mutex_unlock(&nor_in_lock);
		return -EMSGSIZE;
	}

	while (1) {
		if (!nor_in.open) {
			/*
			 * Over, with the whole image or without. Not the job's
			 * own error number, which may be one of this function's.
			 */
			ret = nor_in.ret > 0 ? -EPIPE : nor_in.ret < 0 ? -EIO :
			      len > 0 ? -EMSGSIZE : 1;
			break;
		}

		if (len > 0 && nor_in.have < nor_in.want) {
			size_t n = MIN(len, nor_in.want - nor_in.have);

			memcpy(nor_in.buf + nor_in.have, data, n);
			nor_in.have += n;
			nor_in.left -= n;
			nor_in.stamp = k_uptime_get_32();
			data += n;
			len -= n;
			if (nor_in.have == nor_in.want) {
				k_condvar_broadcast(&nor_in_cond);
			}
			continue;
		}

		if (len == 0 && nor_in.left > 0) {
			break;
		}

		/*
		 * For room, while the flash is busy with the sector before or
		 * the job has not got as far as the flash, or with nothing
		 * left to bring for the flash to have it all
		 */
		if (k_condvar_wait(&nor_in_cond, &nor_in_lock,
				   sys_timepoint_timeout(end)) != 0) {
			ret = len > 0 ? -ETIMEDOUT : -EINPROGRESS;
			break;
		}
	}
	k_mutex_unlock(&nor_in_lock);

	return ret;
}

void nor_write_end(void)
{
	k_mutex_lock(&nor_in_lock, K_FOREVER);
	nor_in.end = true;
	k_condvar_broadcast(&nor_in_cond);
	k_mutex_unlock(&nor_in_lock);
}

int nor_write_next(uint32_t *size, uint32_t *offset, uint32_t *next)
{
	int ret = -EPIPE;

	k_mutex_lock(&nor_in_lock, K_FOREVER);
	if (nor_in.open && !nor_in.end && nor_in.left > 0) {
		*size = job.size;
		*offset = job.offset;
		*next = job.size - nor_in.left;
		ret = 0;
	}
	k_mutex_unlock(&nor_in_lock);

	return ret;
}

/*
 * Take the image from the sender and write it sector by sector. Its
 * first and its last sector may be the image's only in part.
 */
static int nor_receive(const char **error)
{
	uint32_t off = ROUND_DOWN(job.offset, NOR_SECTOR);
	size_t skip = job.offset - off;
	uint32_t left = job.size;
	uint32_t crc = 0;
	int ret;

	while (left > 0) {
		size_t n = MIN(left, NOR_SECTOR - skip);

		ret = nor_fill(nor_buf + skip, n, error);
		if (ret < 0) {
			return ret;
		}
		crc = crc32_ieee_update(crc, nor_buf + skip, n);

		ret = nor_sector(off, skip, n, error);
		if (ret < 0) {
			return ret;
		}
		if (ret > 0) {
			nor_written++;
		} else {
			nor_unchanged++;
		}

		off += NOR_SECTOR;
		skip = 0;
		left -= n;
		nor_done += n;
	}

	nor_crc = crc;

	return 0;
}

/*
 * Read the flash's ID, where its driver can. A flash that does not
 * answer reads as all zeroes or all ones, whichever its data line is
 * pulled to, and so does every sector of it: an image of zeroes would
 * compare equal. So a write reads the ID before its first sector and
 * again after its last.
 */
static int nor_read_id(const char **error)
{
#ifdef CONFIG_FLASH_JESD216_API
	int ret;

	nor_tick();
	ret = flash_read_jedec_id(nor.dev, nor_id);
	if (ret == -ENOTSUP) {
		/* A driver that has no ID to give */
		return 0;
	}
	/* A driver that has started and fails here has given up on its controller */
	if (ret != 0) {
		*error = "read failed";
		return -EIO;
	}
	nor_have_id = true;

	if (nor_id[0] == 0x00 || nor_id[0] == 0xff) {
		LOG_ERR("%s: the ID reads %02x %02x %02x", nor.name, nor_id[0],
			nor_id[1], nor_id[2]);
		*error = "no flash";
		return -ENODEV;
	}
#endif

	return 0;
}

/*
 * The flash driver could not reach the flash when the BMC booted, with
 * the mux at the host, so its node has zephyr,deferred-init and the
 * first job starts it. A job after one that found no flash tries again.
 */
static int nor_open(const char **error)
{
	struct flash_pages_info info;
	uint64_t size;
	int ret;

	nor_flash_size = 0;
	nor_have_id = false;

	nor_tick();
	if (!device_is_ready(nor.dev) && device_init(nor.dev) != 0) {
		*error = "no flash";
		return -ENODEV;
	}

	ret = nor_read_id(error);
	if (ret < 0) {
		return ret;
	}

	/* The last byte of an ID is the capacity as a power of two */
	if (flash_get_size(nor.dev, &size) != 0 || size > UINT32_MAX ||
	    flash_get_page_info_by_offs(nor.dev, 0, &info) != 0 ||
	    info.size != NOR_SECTOR ||
	    (nor_have_id && (nor_id[2] > 31 || BIT(nor_id[2]) != size))) {
		*error = "unsupported flash";
		return -ENOTSUP;
	}
	nor_flash_size = size;

	return 0;
}

/* For a meter or a scope: the mux at the MCU for a while, the flash left alone */
static int nor_hold(const char **error)
{
	atomic_set(&nor_state, NOR_HOLDING);
	LOG_INF("%s: held for %u s", nor.name, job.hold);

	for (unsigned int i = 0; i < job.hold; i++) {
		if (nor_tick()) {
			*error = "aborted";
			return -ECANCELED;
		}

		k_msleep(1000);
	}

	return 0;
}

static void nor_job(void)
{
	const char *error = NULL;
	int ret;

	nor_mux(nor.select_mcu);

	if (job.hold > 0) {
		ret = nor_hold(&error);
		goto out;
	}

	ret = nor_open(&error);
	if (ret < 0) {
		goto out;
	}

	if (job.probe) {
		LOG_INF("%s: a flash of %u sectors answers", nor.name,
			nor_flash_size / NOR_SECTOR);
		goto out;
	}

	if (job.offset > nor_flash_size || job.size > nor_flash_size - job.offset) {
		error = "image beyond the flash";
		ret = -EFBIG;
		goto out;
	}

	atomic_set(&nor_state, NOR_WRITING);
	LOG_INF("%s: writing %u bytes at 0x%x", nor.name, job.size, job.offset);
	ret = nor_receive(&error);
	if (ret == 0) {
		ret = nor_read_id(&error);
	}

out:
	/* The host gets its flash back before it may be powered on */
	nor_mux(nor.select_idle);
	host_power_lockout(false);

	if (ret < 0) {
		LOG_ERR("%s: %s", nor.name, error);
	} else if (!job.probe && job.hold == 0) {
		LOG_INF("%s: wrote %u bytes, crc32 %08x, at 0x%x, %u sectors written, "
			"%u unchanged", nor.name, job.size, nor_crc, job.offset,
			nor_written, nor_unchanged);
	}

	nor_error = error;
	nor_result = ret;
	/*
	 * Last, so that a sender that still waits can power on or write
	 * again at once
	 */
	nor_in_close(ret, NOR_IDLE);
}

static void nor_thread_fn(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	while (1) {
		k_sem_take(&nor_wake, K_FOREVER);
		nor_job();
	}
}

/* Hand a job to the nor thread, on the caller's thread */
static int nor_start(uint32_t size, uint32_t offset, bool probe, unsigned int hold)
{
	int ret = 0;

	if (!nor_ready) {
		return -ENODEV;
	}

	/*
	 * Under the lock: the job before gives the flash up and tells its
	 * sender so in one step, which a new job must not come between
	 */
	k_mutex_lock(&nor_in_lock, K_FOREVER);
	if (atomic_get(&nor_state) != NOR_IDLE) {
		ret = -EALREADY;
		goto out;
	}

	/*
	 * Stamped before the state shows a job, or nor_get_status() could
	 * take the new job for a stalled one. Not while a job runs: its
	 * own stamp is what tells whether it has stalled.
	 */
	atomic_set(&nor_alive, k_uptime_get_32());
	atomic_set(&nor_state, NOR_STARTING);
	/* An abort from here on is meant for this job */
	atomic_clear(&nor_abort_req);

	ret = host_power_lockout(true);
	if (ret < 0) {
		atomic_set(&nor_state, NOR_IDLE);
		goto out;
	}

	job.offset = offset;
	job.size = size;
	job.probe = probe;
	job.hold = hold;

	/* The sender of the job before may have left any of this behind */
	nor_in.want = 0;
	nor_in.have = 0;
	nor_in.left = size;
	nor_in.open = size > 0;
	nor_in.end = false;
	/* A sender left from an earlier write gets no answer of this job's */
	nor_in.ret = 1;

	nor_done = 0;
	nor_written = 0;
	nor_unchanged = 0;
	nor_crc = 0;
	/* nor_error stays: a reader that still has the old result needs it */
	nor_result = 1;
	k_sem_give(&nor_wake);

out:
	k_mutex_unlock(&nor_in_lock);

	return ret;
}

int nor_probe_start(void)
{
	return nor_start(0, 0, true, 0);
}

int nor_hold_start(unsigned int seconds)
{
	if (seconds == 0 || seconds > NOR_HOLD_MAX_S) {
		return -EINVAL;
	}

	return nor_start(0, 0, false, seconds);
}

int nor_write_start(uint32_t size, uint32_t offset)
{
	if (size == 0) {
		return -EINVAL;
	}

	return nor_start(size, offset, false, 0);
}

void nor_abort(void)
{
	atomic_set(&nor_abort_req, 1);
}

static const char *const nor_state_names[] = {
	[NOR_IDLE] = "idle",
	[NOR_STARTING] = "starting",
	[NOR_WRITING] = "writing",
	[NOR_HOLDING] = "holding",
};

void nor_get_status(struct nor_status *st)
{
	uint32_t alive;

	st->name = nor.name;
	st->state = atomic_get(&nor_state);
	st->state_name = nor_state_names[st->state];
	/*
	 * After the state, which a job shows only once it is stamped, and
	 * before the clock: a tick in between would otherwise look like
	 * 49 days of silence.
	 */
	alive = atomic_get(&nor_alive);
	st->stalled = st->state != NOR_IDLE &&
		      k_uptime_get_32() - alive > NOR_STALL_MS;
	st->result = nor_result;
	st->error = st->result < 0 ? nor_error : NULL;
	st->size = job.size;
	st->done = nor_done;
	st->flash_size = nor_flash_size;
	st->crc32 = nor_crc;
	st->offset = job.offset;
	memcpy(st->id, nor_id, sizeof(st->id));
	st->have_id = nor_have_id;
	st->written = nor_written;
	st->unchanged = nor_unchanged;
	st->hold = job.hold > 0;
}

int nor_init(void)
{
	bool ready = nor.enable.port == NULL || gpio_is_ready_dt(&nor.enable);

	for (int i = 0; i < nor.nselect; i++) {
		ready = ready && gpio_is_ready_dt(&nor.select[i]);
	}

	if (!ready) {
		LOG_ERR("%s: NOR GPIO devices not ready", nor.name);
		return -ENODEV;
	}

	/*
	 * The flash is the host's until a job takes it. Not nor_mux(): the
	 * board's hogs already set this state, so there is nothing to
	 * disconnect while it changes. The flash is not touched.
	 */
	nor_select(nor.select_idle);
	if (nor.enable.port != NULL) {
		gpio_pin_configure_dt(&nor.enable, GPIO_OUTPUT_ACTIVE);
	}

	k_thread_create(&nor_thread, nor_stack, K_THREAD_STACK_SIZEOF(nor_stack),
			nor_thread_fn, NULL, NULL, NULL, NOR_PRIO, 0, K_NO_WAIT);
	k_thread_name_set(&nor_thread, "nor");
	nor_ready = true;

	return 0;
}

static const char *nor_start_error(int err)
{
	switch (err) {
	case -EALREADY:
		return "a job is already running";
	case -EPERM:
		return "host is not off";
	case -EBUSY:
		return "host power operation in progress";
	case -ENODEV:
		return "boot flash writer not initialised";
	default:
		return "bad argument";
	}
}

/* Poll until the job is over (idle) or has got as far as it can alone */
static void nor_wait(struct nor_status *st, bool idle)
{
	for (int i = 0; i < 300; i++) {
		nor_get_status(st);
		if (idle ? st->state == NOR_IDLE : st->state != NOR_STARTING) {
			break;
		}
		k_msleep(100);
	}
}

static void nor_print_flash(const struct shell *sh, const struct nor_status *st)
{
	char id[9] = "no ID";

	if (st->have_id) {
		snprintf(id, sizeof(id), "%02x %02x %02x", st->id[0], st->id[1],
			 st->id[2]);
	}
	shell_print(sh, "flash: %s, %u sectors (%u MiB)", id,
		    st->flash_size / NOR_SECTOR, st->flash_size >> 20);
}

static int cmd_nor_status(const struct shell *sh, size_t argc, char **argv)
{
	struct nor_status st;
	int host = host_power_state();

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	nor_get_status(&st);

	shell_print(sh, "%s: %s%s, host %s", st.name, st.state_name,
		    st.stalled ? " (stalled)" : "",
		    host < 0 ? "unknown" : host ? "on" : "off");

	if (st.flash_size > 0) {
		nor_print_flash(sh, &st);
	}

	if (st.result > 0 && st.state == NOR_IDLE) {
		shell_print(sh, "last job: none");
	} else if (st.size == 0 && st.result < 0) {
		shell_print(sh, "last job: failed: %s (err=%d)", st.error, st.result);
	} else if (st.size == 0) {
		shell_print(sh, "last job: %s %s", st.hold ? "hold" : "probe",
			    st.result == 0 ? "ok" : "running");
	} else if (st.result < 0) {
		shell_print(sh, "last job: failed: %s (err=%d), after %u of %u bytes, "
			    "stopped at 0x%x", st.error, st.result, st.done, st.size,
			    st.offset + st.done);
	} else if (st.result == 0) {
		shell_print(sh, "last job: ok, %u bytes, crc32 %08x, at 0x%x, "
			    "%u sectors written, %u unchanged", st.size, st.crc32,
			    st.offset, st.written, st.unchanged);
	} else {
		shell_print(sh, "last job: running, %u of %u bytes, at 0x%x", st.done,
			    st.size, st.offset);
	}

	return 0;
}

static int cmd_nor_probe(const struct shell *sh, size_t argc, char **argv)
{
	struct nor_status st;
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = nor_probe_start();
	if (rc < 0) {
		shell_error(sh, "nor probe failed: %s (err=%d)",
			    nor_start_error(rc), rc);
		return rc;
	}

	nor_wait(&st, true);
	if (st.result < 0) {
		shell_error(sh, "nor probe failed: %s (err=%d)", st.error,
			    st.result);
		return st.result;
	}
	if (st.result > 0) {
		shell_error(sh, "nor probe still running, see nor status");
		return -ETIMEDOUT;
	}

	nor_print_flash(sh, &st);

	return 0;
}

static int cmd_nor_hold(const struct shell *sh, size_t argc, char **argv)
{
	unsigned long seconds = 60;
	struct nor_status st;
	char *end;
	int rc;

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (argc > 1) {
		seconds = strtoul(argv[1], &end, 0);
		if (!isdigit((unsigned char)argv[1][0]) || *end != '\0') {
			seconds = 0;
		}
	}

	/* Out of range either way: no truncation to a time that is in range */
	rc = nor_hold_start(seconds > NOR_HOLD_MAX_S ? 0 : seconds);
	if (rc == -EINVAL) {
		shell_error(sh, "nor hold failed: 1 to %d seconds (err=%d)",
			    NOR_HOLD_MAX_S, rc);
		return rc;
	}
	if (rc < 0) {
		shell_error(sh, "nor hold failed: %s (err=%d)",
			    nor_start_error(rc), rc);
		return rc;
	}

	/* Until the mux is held */
	nor_wait(&st, false);
	if (st.state == NOR_STARTING) {
		shell_error(sh, "nor hold still starting, see nor status");
		return -ETIMEDOUT;
	}

	shell_print(sh, "%s: held for %lu s, nor abort ends it", st.name, seconds);

	return 0;
}

static int cmd_nor_abort(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	nor_abort();

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_nor_cmds,
	SHELL_CMD(status, NULL, "Show the flash and the last job.", cmd_nor_status),
	SHELL_CMD(probe,  NULL, "Take the flash and read its ID.", cmd_nor_probe),
	SHELL_CMD_ARG(hold, NULL,
		      "Take the flash's mux, the flash left alone,\n"
		      "to measure the board.\n"
		      "Usage: nor hold [<seconds>]",
		      cmd_nor_hold, 1, 1),
	SHELL_CMD(abort,  NULL, "Stop the running job.", cmd_nor_abort),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(nor, &sub_nor_cmds, "Boot flash commands", NULL);
