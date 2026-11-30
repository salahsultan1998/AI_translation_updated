'use strict';

const createDialog = document.getElementById('admin-create-dialog');
const createButton = document.getElementById('admin-create-open');
const passwordField = document.getElementById('admin-create-password');
const showPassword = document.getElementById('admin-toggle-password');

createButton.addEventListener('click', () => createDialog.showModal());

for (const button of createDialog.querySelectorAll('[data-close-create]')) {
  button.addEventListener('click', () => createDialog.close());
}

showPassword.addEventListener('change', () => {
  passwordField.type = showPassword.checked ? 'text' : 'password';
});

createDialog.addEventListener('close', () => {
  passwordField.value = '';
  passwordField.type = 'password';
  showPassword.checked = false;
  createButton.focus();
});

if (createDialog.hasAttribute('data-open')) createDialog.showModal();

for (const row of document.querySelectorAll('[data-project-row]')) {
  const accessControl = row.querySelector('[data-project-access]');
  const dependentControls = row.querySelectorAll('[data-project-option]');

  function updateAvailability() {
    for (const control of dependentControls) control.disabled = !accessControl.checked;
  }

  accessControl.addEventListener('change', updateAvailability);
  updateAvailability();
}
