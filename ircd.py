#!/usr/bin/env python3

import functools
import irc.bot
import irc.client
import irc.connection
import logging
import os
import random
import re
import socket
import ssl
import time

from formatting import irc_to_discord

log = logging.getLogger(__name__)

# Seconds
SOCKET_TIMEOUT = 30  # Limit on connecting, the TLS handshake, and any single read or write
ALIVE_CHECK_INTERVAL = 15
PING_AFTER = 60  # Ping the server once it's been silent this long
DEAD_AFTER = 180  # Give up on the connection once it's been silent this long


class ConnectionFactory(irc.connection.Factory):
    """irc's factory has no timeout, so a stalled handshake would block the IRC thread forever"""

    def connect(self, server_address):
        sock = self.wrapper(socket.socket(self.family, socket.SOCK_STREAM))
        try:
            sock.settimeout(SOCKET_TIMEOUT)
            sock.connect(server_address)
        except OSError as error:
            # irc drops the reason when it turns this into a disconnect event
            log.warning("Couldn't connect to %s:%s: %s", *server_address, error)
            sock.close()
            raise
        return sock

    __call__ = connect


class Backoff(irc.bot.ReconnectStrategy):
    """
    Exponential backoff with jitter. Unlike irc's ExponentialBackoff, it starts with a
    short delay and starts over once a connection has proved stable.
    """

    min_interval = 5
    max_interval = 300
    stable_after = 60

    def __init__(self):
        self.attempts = 0
        self.connected_at = None
        self.scheduled = False

    def connected(self):
        self.connected_at = time.monotonic()

    def run(self, bot):
        if self.scheduled or not bot.running:
            return

        # A server that drops us right after welcoming us shouldn't be hammered
        if self.connected_at is not None and time.monotonic() - self.connected_at >= self.stable_after:
            self.attempts = 0
        self.connected_at = None

        # The exponent is bounded so the power doesn't grow without limit during a long outage
        ceiling = min(self.min_interval * 2 ** min(self.attempts, 10), self.max_interval)
        delay = random.uniform(ceiling / 2, ceiling)
        self.attempts += 1
        self.scheduled = True
        log.info("Reconnecting in %.0f seconds (attempt %d)", delay, self.attempts)
        bot.reactor.scheduler.execute_after(delay, functools.partial(self._reconnect, bot))

    def _reconnect(self, bot):
        self.scheduled = False
        if bot.running and not bot.connection.is_connected():
            bot.jump_server()  # Failing to connect is a disconnect event, which calls run() again


def sasl_credentials(config):
    username = config.get("SASL_USERNAME")
    password = config.get("SASL_PASSWORD")
    if not username and not password:
        return None
    if not username or not password:
        raise ValueError("SASL_USERNAME and SASL_PASSWORD must both be set")
    return username, password


class IRC(irc.bot.SingleServerIRCBot):
    thread_lock = None
    running = True
    welcomed = False  # Whether we've ever completed registration
    last_received = 0

    config = None
    connection = None
    discord = None
    bot = None

    def __init__(self, config):
        irc.client.ServerConnection.buffer_class.encoding = "latin-1"
        server_address = (config["SERVER"], config["PORT"])

        wrapper = functools.partial(ssl.create_default_context().wrap_socket, server_hostname=config["SERVER"])
        factory = ConnectionFactory(wrapper=wrapper, ipv6=True)

        # With sasl_login set, the library sends the server password via SASL PLAIN instead of PASS
        sasl = sasl_credentials(config)
        connect_params = {}
        password = None
        if sasl:
            connect_params["sasl_login"], password = sasl

        self.bot = irc.bot.SingleServerIRCBot.__init__(self,
                                                  server_list=[irc.bot.ServerSpec(*server_address, password)],
                                                  connect_factory=factory,
                                                  nickname=config["NICK"],
                                                  realname=config["NICK"] + " Relay",
                                                  recon=Backoff(),
                                                  **connect_params,
                                                  )
        self.config = config

        # Runs before irc's SASL handler (priority -42), which doesn't match UnrealIRCd's "ACK :sasl "
        self.connection.add_global_handler("cap", self._strip_cap_arguments, -50)

    @staticmethod
    def _strip_cap_arguments(connection, event):
        event.arguments[:] = [argument.strip() for argument in event.arguments]

    def set_discord(self, discordd):
        self.discord = discordd

    def set_thread_lock(self, lock):
        self.thread_lock = lock

    def close(self):
        self.running = False
        # Between a disconnect and the next reconnect attempt there's nothing to quit
        if self.connection.is_connected():
            self.connection.quit("Adios!")

    def privmsg(self, target, message):
        self.connection.privmsg(target, message.strip())

    def on_nicknameinuse(self, connection, event):
        connection.nick(connection.get_nickname() + "_")

    def on_login_failed(self, connection, event):
        # Don't run unauthenticated, and don't let the bot's reconnect loop retry bad credentials
        # irc builds this event with its arguments shifted into target, so check both
        reason = event.arguments or event.target or []

        if self.welcomed:
            # The credentials have worked before, so services are probably still coming back up
            log.warning("SASL authentication failed: %s; will retry", " ".join(reason))
            # Deferred because irc still has to send CAP END, which raises if we're disconnected
            self.reactor.scheduler.execute_after(
                0, functools.partial(connection.disconnect, "SASL authentication failed"))
            return

        log.error("SASL authentication failed: %s", " ".join(reason))
        self.running = False
        connection.quit("SASL authentication failed")
        os._exit(1)

    def _connect(self):
        server = self.servers.peek()
        log.info("Connecting to %s:%s", server.host, server.port)
        super()._connect()
        self.last_received = time.monotonic()

    def on_all_raw_messages(self, connection, event):
        self.last_received = time.monotonic()

    def _check_alive(self):
        # A link that dies without being closed never becomes readable, so it has to be probed
        if not self.connection.is_connected():
            return
        silence = time.monotonic() - self.last_received
        if silence >= DEAD_AFTER:
            log.warning("Nothing received from the server for %.0f seconds", silence)
            self.connection.disconnect("Ping timeout")
        elif silence >= PING_AFTER:
            self.connection.ping("keep-alive")

    def on_error(self, connection, event):
        # irc puts the ERROR message in target; it carries the real reason, e.g. a ping timeout or ban
        log.warning("Server error: %s", event.target)

    def on_disconnect(self, connection, event):
        log.warning("Disconnected from %s: %s; will reconnect",
                    connection.get_server_name(), " ".join(event.arguments))

    def on_welcome(self, connection, event):
        self.connection = connection
        self.welcomed = True
        self.recon.connected()
        log.info("Connected to %s as %s", connection.get_server_name(), connection.get_nickname())

        connection.join(
            ','.join([channel for channel in self.config['CHANNELS']]))

    def on_pubmsg(self, connection, event):
        if (event.target in self.config['CHANNELS']):
            with self.thread_lock:
                message = irc_to_discord(event.arguments[0].strip())
                message = "**<{:s}>** {:s}".format(
                    re.sub(r"(]|-|\\|[`*_{}[()#+.!])", r'\\\1', event.source.nick), message)
                self.discord.privmsg(
                    self.config['CHANNELS'][event.target], message)

    def on_action(self, connection, event):
        if (event.target in self.config['CHANNELS']):
            with self.thread_lock:
                message = irc_to_discord(event.arguments[0].strip())
                message = "* {:s} {:s}".format(
                    re.sub(r"(]|-|\\|[`*_{}[()#+.!])", r'\\\1', event.source.nick), message)
                self.discord.privmsg(
                    self.config['CHANNELS'][event.target], message)

    def run(self):
        self.reactor.scheduler.execute_every(ALIVE_CHECK_INTERVAL, self._check_alive)
        self.start()

        if self.running:
            self.running = False
            ircd = IRC({"irc": self.config})
            ircd.set_discord(self.discord)
            self.discord.set_irc(ircd)
            ircd.set_thread_lock(self.thread_lock)
            ircd.run()
