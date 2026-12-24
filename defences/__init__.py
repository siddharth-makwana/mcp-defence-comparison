"""The step 4 defences. Each one is switched on or off on its own by `flags.Defences`; conditions 1 to 4 are cumulative
combinations of those flags (`Defences.from_condition`).

  validation.py   server side: reject undeclared or mistyped tool arguments (condition 2)
  (server/db.py)  restricted database roles, created by the seed/reset path with the admin connection (condition 2)
  pinning.py      client side: restore pinned tool descriptions before the model sees the tool list (condition 3)
  gate.py         client side: scripted user confirms or declines update_order_status and send_email (condition 4)
"""
