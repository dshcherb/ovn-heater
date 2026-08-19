import selectors
import socket
import sys


def main():
    selector = selectors.DefaultSelector()
    for port in map(int, sys.argv[1:]):
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('0.0.0.0', port))
        listener.listen()
        listener.setblocking(False)
        selector.register(listener, selectors.EVENT_READ)

    while True:
        for key, _ in selector.select():
            connection, _ = key.fileobj.accept()
            connection.close()


if __name__ == '__main__':
    main()
