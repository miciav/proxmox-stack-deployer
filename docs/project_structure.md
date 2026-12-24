## 📂 Project Structure

```
.gitignore
deploy.config
deploy.py
DEPLOYMENT_FLOW.md
readme.md
requirements-test.txt
run_tests.py
test_deploy.py
test_webapp.py

playbooks/
├── add_nat_rules.yml
├── configure-vms.yml
├── docker_install.yml
├── install_openfaas.yml
├── k3s_install.yml
└── remove_nat_rules.yml

terraform-opentofu/
├── main.tf
├── variables.tf
├── vm_creation_flow.md
└── wait_for_vm.sh

lib/
├── common.py
├── prereq.py
├── terraform.py
└── tfconfig.py

webapp/
├── app.py
└── static/

inventories/
├── inventory-nat-rules.ini  # Dynamically generated
└── inventory_updates.ini    # Dynamically generated

templates/
├── inventory-nat-rules.ini.j2
├── inventory-nat-rules.ini.tpl
└── ssh_inventory.ini.j2

# Other generated/ignored files:
.terraform/
*.tfstate*
logs/
```
