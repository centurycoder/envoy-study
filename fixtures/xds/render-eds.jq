def resolved($backend; $address):
  if $address == "" then error("missing runtime address for \($backend)")
  else $address
  end;

walk(
  if type != "object" then .
  elif (.socket_address | type) != "object" then .
  elif .socket_address.address == "@stable@" then .socket_address.address = resolved("stable"; $stable)
  elif .socket_address.address == "@canary@" then .socket_address.address = resolved("canary"; $canary)
  else .
  end
)
