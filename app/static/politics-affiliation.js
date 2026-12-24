(() => {
  'use strict';
  const form=document.getElementById('politics-affiliation-form');
  if (!form) return;
  const groups=form.querySelectorAll('[data-affiliation-country]');
  function updateCountry() {
    const country=form.querySelector('[name="country"]:checked').value;
    groups.forEach(group => {
      const active=group.dataset.affiliationCountry===country;
      group.hidden=!active;
      group.disabled=!active;
      if (!active) group.querySelectorAll('[name="party"]').forEach(radio => {radio.checked=false;});
    });
  }
  form.querySelectorAll('[name="country"]').forEach(radio => radio.addEventListener('change',updateCountry));
  updateCountry();
})();
