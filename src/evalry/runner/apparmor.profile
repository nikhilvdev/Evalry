# AppArmor profile for Evalry sandbox containers. Docker's default template, with the network families that can leave the
# container denied outright, so a container that somehow regained a network namespace still cannot open an IP, netlink or raw
# socket. Load on the runner node, then name it in EVALRY_APPARMOR_PROFILE:
#   sudo apparmor_parser -r -W src/evalry/runner/apparmor.profile
# It has only been read against Docker's template, not loaded: confirm with `evalry node-check` and the sandbox escape tests on
# the Linux node before relying on it (Docker Desktop's VM has no AppArmor).
#include <tunables/global>

profile evalry-sandbox flags=(attach_disconnected,mediate_deleted) {
  #include <abstractions/base>

  deny network inet,
  deny network inet6,
  deny network netlink,
  deny network packet,
  deny network raw,

  capability,
  file,
  umount,

  deny @{PROC}/* w,
  deny @{PROC}/{[^1-9],[^1-9][^0-9],[^1-9s][^0-9y][^0-9s],[^1-9][^0-9][^0-9][^0-9]*}/** w,
  deny @{PROC}/sys/[^k]** w,
  deny @{PROC}/sys/kernel/{?,??,[^s][^h][^m]**} w,
  deny @{PROC}/sysrq-trigger rwklx,
  deny @{PROC}/kcore rwklx,

  deny mount,

  deny /sys/[^f]*/** wklx,
  deny /sys/f[^s]*/** wklx,
  deny /sys/fs/[^c]*/** wklx,
  deny /sys/fs/c[^g]*/** wklx,
  deny /sys/fs/cg[^r]*/** wklx,
  deny /sys/firmware/** rwklx,
  deny /sys/kernel/security/** rwklx,

  ptrace (trace,read,tracedby,readby) peer=evalry-sandbox,
}
