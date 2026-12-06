"""First-run Windows bridge configuration. Secrets stay out of shell command lines."""
from getpass import getpass
from pathlib import Path

def main():
    role=(input("Bridge role (feed, master, or client): ") or "feed").strip()
    if role not in ("feed","master","client"): raise SystemExit("Invalid bridge role; choose feed, master or client")
    config={"BRIDGE_ROLE":role}
    for name,prompt in (("BACKEND_URL","Engine API HTTPS base URL"),("BRIDGE_ACCOUNT","Engine account key"),
                        ("MT5_TERMINAL_PATH","MT5 terminal64.exe full path"),("MT5_LOGIN","Connected MT5 login"),
                        ("MT5_SERVER","Exact MT5 server")):
        value=input(prompt+": ").strip()
        if not value or "\n" in value or "\r" in value or "${" in value: raise SystemExit("Invalid configuration value")
        config[name]=value
    # A feed terminal needs its own account credential, a master terminal the
    # owner's gateway secret, and a client terminal the user's own licence key.
    secrets={"feed":[("BRIDGE_SECRET","Account feed secret")],
             "master":[("MOBILE_SIGNALS_SECRET","Owner gateway secret")],
             "client":[("MT5_LICENSE_KEY","EA licence key")]}[role]
    if role=="client":
        device=input("Activated device id: ").strip()
        if not device or "\n" in device or "\r" in device: raise SystemExit("Invalid device id")
        config["BRIDGE_DEVICE_ID"]=device
    elif role!="master":
        mapping=input("Optional local symbol map (GER40:Germany 40,US100:US Tech 100): ").strip()
        if mapping and "\n" in mapping: raise SystemExit("Invalid symbol map")
        if mapping: config["MT5_SYMBOL_MAP"]=mapping
    for name,prompt in secrets:
        value=getpass(prompt+": ").strip()
        if not value or "\n" in value or "\r" in value or "${" in value: raise SystemExit("Invalid configuration value")
        config[name]=value
    if not Path(config["MT5_TERMINAL_PATH"]).is_file(): raise SystemExit("Terminal executable missing")
    with Path(__file__).with_name(".bridge.env").open("x",encoding="utf-8") as f:
        for k,v in config.items():
            escaped=v.replace("\\","\\\\").replace("'","\\'")
            f.write(f"{k}='{escaped}'\n")

if __name__=="__main__": main()
