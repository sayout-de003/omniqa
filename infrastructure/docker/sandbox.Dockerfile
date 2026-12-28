# Docker daemon for the repair sandbox. It runs without root on the host and listens on a socket file only.
FROM docker:29-dind-rootless@sha256:e56c5ebc87cf108b571f65b11955793eeeda593c7ef40565e368a222c28f9ad9
USER root
RUN install -d -o rootless -g rootless -m 0750 /sandbox
USER rootless
# Group 0 in here is group 1000 outside, which the repair worker is in. The data is one level below the volume, because
# the daemon changes the mode of its folder and a mounted folder can belong to someone else.
CMD ["dockerd", "--host=unix:///sandbox/docker.sock", "--group=0", "--data-root=/home/rootless/.local/share/docker/root"]
