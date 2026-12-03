/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(jtag_server_ws, LOG_LEVEL_INF);

#include <zephyr/posix/fcntl.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/net/socket.h>
#include <zephyr/net/socket_service.h>
#include <zephyr/net/http/service.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/websocket.h>
#include <errno.h>
#include <unistd.h>
#include <sys/socket.h>
#include <string.h>

#include "jtag.h"
#include "jtag_server_tcp.h"
#include "http.h"

/*
 * Receive buffer size.
 */
#define WS_RX_BUF_SIZE 32

struct jtag_websocket {
        /** Array for sockets used by the websocket service. */
        struct zsock_pollfd fds[1];
	int jtag_nr;
	struct jtag *jtag;
};

static struct jtag_websocket jtag_websocket;

static void ws_server_cb(struct net_socket_service_event *evt);

NET_SOCKET_SERVICE_SYNC_DEFINE_STATIC(jtag_ws_server, ws_server_cb, 1);

static void ws_end_client_connection(struct jtag_websocket *ws)
{
	LOG_INF("Closing connection to #%d", ws->fds[0].fd);

	(void)net_socket_service_unregister(&jtag_ws_server);
	(void)websocket_unregister(ws->fds[0].fd);

	ws->fds[0].fd = -1;
	jtag_port_release(ws->jtag);
}

static ssize_t ws_send(struct jtag_websocket *ws, const void *buf, size_t size, bool block)
{
	size_t copied = 0;
	ssize_t ret;

	if (ws->fds[0].fd < 0) {
		return -ENOTCONN;
	}

	while (copied < size) {
		/*
		 * Binary format should be used because we can't control what the jtag
		 * sends, and text requires valid UTF-8 or the websocket connection gets
		 * closed.
		 */
		ret = websocket_send_msg(ws->fds[0].fd, (uint8_t *)buf + copied, size - copied,
					 WEBSOCKET_OPCODE_DATA_BINARY, false, true, block ? SYS_FOREVER_MS : 0);
		if (ret < 0) {
			if (errno == EAGAIN && !block)
				return copied;
			if (copied)
				ret = copied;
			else
				ret = -errno;
			LOG_ERR("Failed to send (err %zd), shutting down", ret);
			ws_end_client_connection(ws);
			return ret;
		}

		copied += ret;
	}

	return copied;
}

static ssize_t ws_recv(struct jtag_websocket *ws, void *buf, size_t size, bool block)
{
	ssize_t ret;
	uint32_t message_type;
	uint64_t remaining;

	ret = websocket_recv_msg(ws->fds[0].fd, buf, size,
				&message_type, &remaining, block ? SYS_FOREVER_MS : 0);
	if (ret < 0) {
		LOG_DBG("Websocket client error %d", ret);
		if (errno == EAGAIN && !block)
			return -EAGAIN;
		ws_end_client_connection(ws);
		return -errno;
	} else if (ret == 0) {
		LOG_DBG("Websocket client closed connection");
		ws_end_client_connection(ws);
		return 0;
	}

	return ret;
}

static uint8_t ws_recv_buf[WS_RX_BUF_SIZE];

static void ws_server_cb(struct net_socket_service_event *evt)
{
	net_socklen_t optlen = sizeof(int);
	struct jtag_websocket *ws;
	struct jtag *jtag;
	int sock_error;

	ws = (struct jtag_websocket *)evt->user_data;
	jtag = ws->jtag;

	if ((evt->event.revents & ZSOCK_POLLERR) ||
	    (evt->event.revents & ZSOCK_POLLNVAL)) {
		(void)zsock_getsockopt(evt->event.fd, ZSOCK_SOL_SOCKET,
				       ZSOCK_SO_ERROR, &sock_error, &optlen);
		LOG_ERR("Websocket socket %d error (%d)", evt->event.fd, sock_error);

		if (evt->event.fd == ws->fds[0].fd) {
			return ws_end_client_connection(ws);
		}

		return;
	}

	if (!(evt->event.revents & ZSOCK_POLLIN))
		return;

	if (evt->event.fd != ws->fds[0].fd)
		return;

	ssize_t rc;

	rc = ws_recv(ws, ws_recv_buf, sizeof(ws_recv_buf), false);
	if (rc <= 0)
		return;

	uint8_t replies[WS_RX_BUF_SIZE];
	size_t nreplies = 0;

	for (int n = 0; n < rc; n++) {
		unsigned char cmd = ws_recv_buf[n];
		unsigned char reply;
		bool has_reply;

		if (!jtag_remote_bitbang(jtag, cmd, &has_reply, &reply)) {
			LOG_INF("%s: client sent Quit.", jtag->name);
			ws_end_client_connection(ws);
			return;
		}
		if (has_reply)
			replies[nreplies++] = reply;

	}

	if (nreplies > 0 && ws_send(ws, replies, nreplies, true) < 0) {
		LOG_WRN("%s: client send() error: %d", jtag->name, errno);
		ws_end_client_connection(ws);
	}
}

static int jtag_ws_http_cb(int ws_socket, struct http_request_ctx *request_ctx, void *user_data)
{
	struct jtag_websocket *ctx = user_data;
	int ret;

	if (ws_socket < 0) {
		LOG_ERR("Invalid socket %d", ws_socket);
		return -EBADF;
	}

	ret = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (ret < 0)
		return ret;

	if (!ctx->jtag)
		return -EIO;
	if (ctx->fds[0].fd >= 0)
		return -EBUSY;
	if (!jtag_port_claim(ctx->jtag))
		return -EBUSY;

	ctx->fds[0].fd = ws_socket;
	ctx->fds[0].events = ZSOCK_POLLIN;

	ret = net_socket_service_register(&jtag_ws_server, ctx->fds,
					  ARRAY_SIZE(ctx->fds), ctx);
	if (ret < 0) {
		LOG_ERR("Failed to register socket service, %d", ret);
		jtag_port_release(ctx->jtag);
		goto error;
	}

	LOG_INF("%s connected client", __func__);

	return 0;

error:
	if (ctx->fds[0].fd >= 0) {
		(void)zsock_close(ctx->fds[0].fd);
		ctx->fds[0].fd = -1;
	}

	return ret;
}

static uint8_t ws_recv_buf_jtag_service[WS_RX_BUF_SIZE];

struct http_resource_detail_websocket ws_res_detail_jtag_service = {
	.common = {
		.type = HTTP_RESOURCE_TYPE_WEBSOCKET,

		/* We need HTTP/1.1 GET method for upgrading */
		.bitmask_of_supported_http_methods = BIT(HTTP_GET),
	},
	.cb = jtag_ws_http_cb,
	.data_buffer = ws_recv_buf_jtag_service,
	.data_buffer_len = sizeof(ws_recv_buf_jtag_service),
	.user_data = &jtag_websocket,
};
ALL_HTTP_RESOURCE_DEFINE(jtag_ws, "/jtag/jtag",
			 &ws_res_detail_jtag_service);

int jtag_server_ws_init(void)
{
	LOG_INF("Starting websocket server");

	memset(&jtag_websocket, 0, sizeof(jtag_websocket));
	jtag_websocket.fds[0].fd = -1;
	jtag_websocket.jtag = jtag_get_port(0);

	return 0;
}
