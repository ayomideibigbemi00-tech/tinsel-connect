# Publish the hub inside your private tailnet over HTTPS (never the public internet).
# The iPhone then opens https://<laptop-name>.<tailnet>.ts.net
# Needs: Tailscale signed in, MagicDNS and HTTPS certificates enabled in the admin console
# (https://login.tailscale.com/admin/dns).
tailscale serve --bg --https=443 http://127.0.0.1:8765
tailscale serve status
